"""Session-bound vs bare worktree ownership classifier and stitcher.

Enforces the architectural distinction between:

* **session-bound** worktrees — worktrees with their own registered Copilot
  session(s) or resolved head session; and
* **bare** worktrees — sessionless checkouts (paired knowledge companions,
  child/allocation worktrees, or headless delegate checkouts) that must always
  be owned by a session-bound worktree/session.

Strictly read-only: coordinates ledger metadata with bounded session-state
sweeps from :mod:`ownership_transcript_sweep`. Mutations live exclusively in
:mod:`ownership_doctor` under per-record locks.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from . import config as cfg
from . import (
    ownership_transcript_sweep as sweep,
    session_cwd_guard,
    sessions,
    tracking,
    tracking_controller_relations as ctrl,
    tracking_lookup,
    worktree_identity,
)
from .ownership_transcript_sweep import (
    DEFAULT_MAX_BYTES_PER_FILE as DEFAULT_MAX_BYTES_PER_FILE,
    DEFAULT_MAX_FILES_PER_SESSION as DEFAULT_MAX_FILES_PER_SESSION,
    DEFAULT_MAX_SESSIONS as DEFAULT_MAX_SESSIONS,
    DEFAULT_MAX_TOTAL_BYTES as DEFAULT_MAX_TOTAL_BYTES,
    EvidenceCitation as EvidenceCitation,
    SessionMetadata as SessionMetadata,
    SweepStats as SweepStats,
    is_reparse_or_symlink as _is_reparse_or_symlink,
    read_session_metadata as read_session_metadata,
    safe_session_id as _safe_session_id,
)

WorktreeOwnershipClass = Literal["session-bound", "bare"]
FindingSeverity = Literal["error", "warning", "info"]


@dataclass(frozen=True)
class OwnershipFinding:
    """One ownership or duplicate-head finding for a local worktree record."""

    worktree_id: str
    repo: str
    status: str
    ownership_class: WorktreeOwnershipClass
    kind: str
    severity: FindingSeverity
    repairable: bool
    detail: str
    target_owner_ref: str | None = None
    target_owner_creation_nonce: str | None = None
    target_session_id: str | None = None
    winning_worktree_id: str | None = None
    evidence: tuple[EvidenceCitation, ...] = ()
    scan_complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_id": self.worktree_id,
            "repo": self.repo,
            "status": self.status,
            "ownership_class": self.ownership_class,
            "kind": self.kind,
            "severity": self.severity,
            "repairable": self.repairable,
            "detail": self.detail,
            "target_owner_ref": self.target_owner_ref,
            "target_session_id": self.target_session_id,
            "winning_worktree_id": self.winning_worktree_id,
            "scan_complete": self.scan_complete,
            "evidence": [item.to_dict() for item in self.evidence],
        }


def _bare_finding(
    rec: tracking.WorktreeRecord,
    *,
    kind: str,
    detail: str,
    severity: FindingSeverity = "warning",
    repairable: bool = False,
    target_owner_ref: str | None = None,
    target_owner_creation_nonce: str | None = None,
    target_session_id: str | None = None,
    evidence: Iterable[EvidenceCitation] = (),
    scan_complete: bool = True,
) -> OwnershipFinding:
    return OwnershipFinding(
        worktree_id=rec.worktree_id,
        repo=rec.repo,
        status=rec.status,
        ownership_class="bare",
        kind=kind,
        severity=severity,
        repairable=repairable,
        detail=detail,
        target_owner_ref=target_owner_ref,
        target_owner_creation_nonce=target_owner_creation_nonce,
        target_session_id=target_session_id,
        evidence=tuple(evidence),
        scan_complete=scan_complete,
    )


def classify_worktree_ownership(
    record: tracking.WorktreeRecord,
) -> WorktreeOwnershipClass:
    """Classify a worktree record as ``session-bound`` or ``bare``."""
    if record.sessions or record.resolved_head_session:
        return "session-bound"
    return "bare"


def _index_local_records(
    records: Iterable[tracking.WorktreeRecord],
) -> tuple[
    dict[tuple[str, str], tracking.WorktreeRecord],
    dict[str, list[tracking.WorktreeRecord]],
    dict[str, list[tracking.WorktreeRecord]],
]:
    by_key: dict[tuple[str, str], tracking.WorktreeRecord] = {}
    by_id: dict[str, list[tracking.WorktreeRecord]] = {}
    by_session: dict[str, list[tracking.WorktreeRecord]] = {}
    for rec in records:
        if rec.status == "archived":
            continue
        by_key[(rec.repo, rec.worktree_id)] = rec
        by_id.setdefault(rec.worktree_id, []).append(rec)
        for entry in rec.sessions or ():
            if entry.session_id:
                by_session.setdefault(entry.session_id, []).append(rec)
    return by_key, by_id, by_session


def _resolve_session_owning_worktree(
    session_id: str,
    *,
    by_key: dict[tuple[str, str], tracking.WorktreeRecord],
    by_id: dict[str, list[tracking.WorktreeRecord]],
    by_session: dict[str, list[tracking.WorktreeRecord]],
    ownership: session_cwd_guard.OwnershipSnapshot,
    session_state_dir: Path | None = None,
    meta_cache: dict[str, SessionMetadata | None] | None = None,
    read_errors: list[str] | None = None,
) -> tuple[
    Literal["worktree", "anchor", "ambiguous", "unknown"],
    tracking.WorktreeRecord | None,
    str,
    list[EvidenceCitation],
]:
    """Resolve the owning local session-bound worktree (or anchor) for ``session_id``."""
    meta = read_session_metadata(
        session_id,
        session_state_dir=session_state_dir,
        cache=meta_cache,
        read_errors=read_errors,
    )
    candidates: dict[tuple[str, str], tracking.WorktreeRecord] = {}
    citations: list[EvidenceCitation] = []

    if meta is not None and meta.had_read_errors:
        return "ambiguous", None, "unreadable or invalid session metadata", citations

    if meta is not None and meta.binding_worktree_id:
        bound_rec: tracking.WorktreeRecord | None = None
        if meta.binding_project:
            bound_rec = by_key.get((meta.binding_project, meta.binding_worktree_id))
            if bound_rec is None:
                return (
                    "ambiguous",
                    None,
                    f"worktree-binding.json names unavailable record {meta.binding_project}/{meta.binding_worktree_id}",
                    citations,
                )
        else:
            matches = by_id.get(meta.binding_worktree_id, [])
            if len(matches) == 1:
                bound_rec = matches[0]
            elif len(matches) > 1:
                return (
                    "ambiguous",
                    None,
                    f"unqualified worktree-binding.json id {meta.binding_worktree_id!r} matches multiple projects",
                    citations,
                )
            else:
                return (
                    "ambiguous",
                    None,
                    f"unqualified worktree-binding.json id {meta.binding_worktree_id!r} names unavailable record",
                    citations,
                )
        if bound_rec is not None:
            if (
                meta.binding_creation_nonce
                and bound_rec.creation_nonce
                and meta.binding_creation_nonce != bound_rec.creation_nonce
            ):
                return (
                    "ambiguous",
                    None,
                    f"worktree-binding.json creationNonce does not match current {bound_rec.repo}/{bound_rec.worktree_id}",
                    citations,
                )
            if meta.binding_worktree_dir:
                b_kind, b_proj, b_name, _b_path = ownership.owner_of(meta.binding_worktree_dir)
                if b_kind == "anchor":
                    return (
                        "ambiguous",
                        None,
                        f"worktree-binding.json worktreeDir points into anchor '{b_name}' instead of {bound_rec.repo}/{bound_rec.worktree_id}",
                        citations,
                    )
                if b_kind == "worktree" and (
                    (b_proj and b_proj != bound_rec.repo) or b_name != bound_rec.worktree_id
                ):
                    return (
                        "ambiguous",
                        None,
                        f"worktree-binding.json worktreeDir points to {b_proj or '?'}/{b_name} instead of {bound_rec.repo}/{bound_rec.worktree_id}",
                        citations,
                    )
            candidates[(bound_rec.repo, bound_rec.worktree_id)] = bound_rec
            citations.append(
                EvidenceCitation(
                    session_id=session_id,
                    file="worktree-binding.json",
                    line=None,
                    event_type="sidecar",
                    tool_name=None,
                    match_kind="worktree-binding",
                    detail=f"bound to {bound_rec.repo}/{bound_rec.worktree_id}",
                )
            )

    if meta is not None and meta.workspace_cwd:
        owner_kind, owner_proj, owner_name, owner_path = ownership.owner_of(meta.workspace_cwd)
        if owner_kind == "anchor":
            citations.append(
                EvidenceCitation(
                    session_id=session_id,
                    file="workspace.yaml",
                    line=None,
                    event_type="workspace",
                    tool_name=None,
                    match_kind="anchor-cwd",
                    detail=f"workspace cwd belongs to repository anchor '{owner_name}'",
                )
            )
            if candidates:
                names = ", ".join(sorted(f"{p}/{w}" for p, w in candidates))
                return (
                    "ambiguous",
                    None,
                    f"workspace cwd is anchor '{owner_name}' but worktree-binding.json points to {names}",
                    citations,
                )
            return "anchor", None, f"anchor '{owner_name}' ({owner_path})", citations
        elif owner_kind == "worktree":
            ws_rec: tracking.WorktreeRecord | None = None
            if owner_proj:
                ws_rec = by_key.get((owner_proj, owner_name))
                if ws_rec is None:
                    return (
                        "ambiguous",
                        None,
                        f"workspace cwd resolves to unavailable/archived record {owner_proj}/{owner_name}",
                        citations,
                    )
            else:
                matches = by_id.get(owner_name, [])
                if len(matches) == 1:
                    ws_rec = matches[0]
                elif len(matches) > 1:
                    return (
                        "ambiguous",
                        None,
                        f"workspace cwd id {owner_name!r} matches multiple projects",
                        citations,
                    )
            if ws_rec is not None:
                candidates[(ws_rec.repo, ws_rec.worktree_id)] = ws_rec
                citations.append(
                    EvidenceCitation(
                        session_id=session_id,
                        file="workspace.yaml",
                        line=None,
                        event_type="workspace",
                        tool_name=None,
                        match_kind="workspace-cwd",
                        detail=f"workspace cwd resolves to {ws_rec.repo}/{ws_rec.worktree_id}",
                    )
                )

    if not candidates:
        registered = [
            rec for rec in by_session.get(session_id, [])
            if rec.status != "archived"
        ]
        for rec in registered:
            candidates[(rec.repo, rec.worktree_id)] = rec
            citations.append(
                EvidenceCitation(
                    session_id=session_id,
                    file=f"{rec.worktree_id}.yaml",
                    line=None,
                    event_type="ledger",
                    tool_name=None,
                    match_kind="registered-session",
                    detail=f"session registered on {rec.repo}/{rec.worktree_id}",
                )
            )

    if len(candidates) == 1:
        rec = next(iter(candidates.values()))
        return "worktree", rec, f"{rec.repo}/{rec.worktree_id}", citations
    if len(candidates) > 1:
        names = ", ".join(sorted(f"{p}/{w}" for p, w in candidates))
        return "ambiguous", None, f"competing candidate worktrees: {names}", citations
    return "unknown", None, "no local workspace or binding evidence", citations


def _format_owner_ref(
    owner_rec: tracking.WorktreeRecord,
    session_id: str | None = None,
) -> str:
    machine = owner_rec.execution_machine or owner_rec.machine or cfg.detect_machine()
    return tracking.format_claim_ref(
        machine, owner_rec.repo, owner_rec.worktree_id, session_id,
    )


def _conflicting_controller_relation(
    record: tracking.WorktreeRecord,
    *,
    target_owner_ref: str,
    target_session_id: str | None = None,
) -> str | None:
    """Return a refusal reason if existing controller metadata conflicts with ``target_owner_ref``."""
    if record.controller_metadata_opaque:
        return "controller metadata is opaque"
    parsed_target = tracking.parse_claim_ref(target_owner_ref)
    eff_session = target_session_id or (parsed_target.session if parsed_target else None)
    relations_to_check = list(record.controllers or ())
    if not relations_to_check and (record.caller_worktree or record.owner_ref):
        try:
            relations_to_check.extend(ctrl.derive_legacy_controller_relations(record))
        except tracking.ControllerRelationError as exc:
            return f"legacy controller metadata invalid: {exc}"
    elif record.caller_worktree:
        from pathlib import PureWindowsPath

        caller_parsed = tracking.parse_claim_ref(record.caller_worktree)
        if caller_parsed is not None and caller_parsed.worktree_id:
            caller_ref_check = record.caller_worktree
            if not caller_parsed.is_qualified and any(sep in caller_parsed.worktree_id for sep in ("\\", "/")):
                caller_ref_check = PureWindowsPath(caller_parsed.worktree_id).name
            if caller_ref_check and not ctrl._controller_refs_overlap(caller_ref_check, target_owner_ref):
                return (
                    f"legacy caller_worktree '{record.caller_worktree}' "
                    f"conflicts with candidate owner '{target_owner_ref}'"
                )
    for relation in relations_to_check:
        if relation.controller_ref:
            if not ctrl._controller_refs_overlap(relation.controller_ref, target_owner_ref):
                if (
                    relation.state == "active"
                    or relation.source == "explicit"
                    or (eff_session is not None and relation.controller_session_id == eff_session)
                ):
                    return (
                        f"existing {relation.source} controller '{relation.controller_ref}' "
                        f"conflicts with candidate owner '{target_owner_ref}'"
                    )
            elif (
                eff_session is not None
                and relation.controller_session_id
                and relation.controller_session_id != eff_session
                and (relation.state == "active" or relation.source == "explicit")
            ):
                return (
                    f"existing {relation.source} controller '{relation.controller_ref}' "
                    f"binds session '{relation.controller_session_id}' instead of '{eff_session}'"
                )
        else:
            if relation.source == "explicit" and (
                relation.state == "active"
                or (eff_session is not None and relation.controller_session_id == eff_session)
            ):
                return (
                    f"existing explicit session controller '{relation.controller_session_id}' "
                    f"must not be overwritten by owner stitch '{target_owner_ref}'"
                )
            if (
                relation.state == "active"
                and eff_session is not None
                and relation.controller_session_id
                and relation.controller_session_id != eff_session
            ):
                return (
                    f"existing active {relation.source} controller '{relation.controller_session_id}' "
                    f"conflicts with candidate owner session '{eff_session}'"
                )
    return None


def _reciprocal_pair_owner(
    record: tracking.WorktreeRecord,
    by_key: dict[tuple[str, str], tracking.WorktreeRecord],
) -> tuple[tracking.WorktreeRecord | None, str]:
    """Validate reciprocal pair identity, kind, locality, and session-bound ownership."""
    if not record.is_paired or record.pair_role != "knowledge" or not record.pair_ref:
        return None, ""
    parsed = tracking.parse_claim_ref(record.pair_ref)
    if parsed is None or not parsed.is_qualified or not parsed.project or not parsed.worktree_id:
        return None, "pair_ref is not a qualified worktree reference"
    sibling = by_key.get((parsed.project, parsed.worktree_id))
    if sibling is None:
        return None, f"paired harness record {parsed.project}/{parsed.worktree_id} not found locally"
    if not tracking_lookup.reciprocal_pair_subjects(record, sibling):
        return None, f"sibling {sibling.worktree_id} does not form a valid reciprocal worktree pair"
    from . import record_reporting

    if not record_reporting.same_reporter(record, sibling):
        return None, f"sibling {sibling.worktree_id} belongs to a different execution space"
    if classify_worktree_ownership(sibling) != "session-bound":
        return None, f"paired harness {sibling.worktree_id} is itself bare (not session-bound)"
    return sibling, ""


def _self_referential_controller_sessions(record: tracking.WorktreeRecord) -> list[str]:
    own = {entry.session_id for entry in (record.sessions or ()) if entry.session_id}
    if not own:
        return []
    found: list[str] = []
    for relation in record.controllers or ():
        if (
            relation.state == "active"
            and relation.source == "parent-session"
            and relation.controller_ref is None
            and relation.controller_session_id in own
        ):
            found.append(relation.controller_session_id)
    return found


def ledger_ownership_summary(
    records: Iterable[tracking.WorktreeRecord],
) -> dict[str, int]:
    """Cheap ledger-only ownership counts for ordinary ``doctor`` (zero transcript I/O)."""
    session_bound = 0
    bare_total = 0
    bare_missing_owner = 0
    self_ref_controllers = 0
    head_owners: dict[str, list[str]] = {}
    for rec in records:
        if rec.status == "archived":
            continue
        cls = classify_worktree_ownership(rec)
        if cls == "session-bound":
            session_bound += 1
        else:
            bare_total += 1
            if not rec.owner_ref:
                bare_missing_owner += 1
        if _self_referential_controller_sessions(rec):
            self_ref_controllers += 1
        head = rec.resolved_head_session
        if head:
            head_owners.setdefault(head, []).append(rec.worktree_id)
    duplicate_heads = sum(1 for owners in head_owners.values() if len(owners) > 1)
    return {
        "session_bound": session_bound,
        "bare_total": bare_total,
        "bare_missing_owner": bare_missing_owner,
        "self_referential_controllers": self_ref_controllers,
        "duplicate_heads": duplicate_heads,
    }


def audit_ownership(
    records: Iterable[tracking.WorktreeRecord],
    *,
    worktree_id: str | None = None,
    session_state_dir: Path | None = None,
    ownership_snapshot: session_cwd_guard.OwnershipSnapshot | None = None,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    max_files_per_session: int = DEFAULT_MAX_FILES_PER_SESSION,
    max_bytes_per_file: int = DEFAULT_MAX_BYTES_PER_FILE,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> tuple[list[OwnershipFinding], dict[str, int], SweepStats]:
    """Audit session-bound vs bare ownership and duplicate heads across ``records``."""
    all_records = [rec for rec in records if rec.status != "archived"]
    summary = ledger_ownership_summary(all_records)
    by_key, by_id, by_session = _index_local_records(all_records)
    state_dir = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    first_proj = next((rec.repo for rec in all_records if rec.repo), None)
    ownership = (
        ownership_snapshot
        if ownership_snapshot is not None
        else session_cwd_guard.build_ownership_snapshot(first_proj)
    )

    selected = (
        [rec for rec in all_records if rec.worktree_id == worktree_id]
        if worktree_id
        else all_records
    )

    findings: list[OwnershipFinding] = []
    need_transcript_sweep: list[tracking.WorktreeRecord] = []
    parent_session_candidates: dict[tuple[str, str], tuple[tracking.WorktreeRecord, tracking.WorktreeRecord]] = {}
    meta_cache: dict[str, SessionMetadata | None] = {}
    meta_errors: list[str] = []

    # 1. Self-referential parent-session controllers
    for rec in selected:
        for sid in _self_referential_controller_sessions(rec):
            findings.append(
                OwnershipFinding(
                    worktree_id=rec.worktree_id,
                    repo=rec.repo,
                    status=rec.status,
                    ownership_class=classify_worktree_ownership(rec),
                    kind="self-referential-parent-session",
                    severity="warning",
                    repairable=True,
                    target_session_id=sid,
                    detail=(
                        f"active parent-session controller '{sid}' is this worktree's "
                        "own registered session"
                    ),
                    evidence=(
                        EvidenceCitation(
                            session_id=sid,
                            file=f"{rec.worktree_id}.yaml",
                            line=None,
                            event_type="ledger",
                            tool_name=None,
                            match_kind="self-referential-controller",
                            detail=f"session {sid} appears in both sessions[] and parent-session controller",
                        ),
                    ),
                )
            )

    # 2. Bare worktrees missing owner_ref
    for rec in selected:
        if classify_worktree_ownership(rec) != "bare" or rec.owner_ref:
            continue
        if rec.is_paired and rec.pair_role == "knowledge":
            sibling, err = _reciprocal_pair_owner(rec, by_key)
            if sibling is not None:
                owner_ref = _format_owner_ref(sibling)
                conflict = _conflicting_controller_relation(rec, target_owner_ref=owner_ref)
                if conflict is not None:
                    findings.append(_bare_finding(
                        rec, kind="ambiguous-owner",
                        detail=f"paired knowledge worktree has conflicting controller metadata ({conflict})",
                    ))
                else:
                    findings.append(_bare_finding(
                        rec, kind="paired-missing-owner", repairable=True,
                        target_owner_ref=owner_ref,
                        target_owner_creation_nonce=sibling.creation_nonce,
                        detail=f"paired knowledge worktree missing owner_ref; reciprocal harness is {sibling.worktree_id}",
                        evidence=(EvidenceCitation(
                            session_id=None, file=f"{sibling.worktree_id}.yaml", line=None,
                            event_type="ledger", tool_name=None, match_kind="reciprocal-pair",
                            detail=f"{sibling.repo}/{sibling.worktree_id} reciprocally pairs back to {rec.worktree_id}",
                        ),),
                    ))
            else:
                findings.append(_bare_finding(
                    rec, kind="unresolved-bare",
                    detail=f"paired knowledge worktree missing owner_ref ({err})",
                ))
            continue

        if rec.parent_session:
            outcome, owner_rec, desc, cites = _resolve_session_owning_worktree(
                rec.parent_session,
                by_key=by_key,
                by_id=by_id,
                by_session=by_session,
                ownership=ownership,
                session_state_dir=state_dir,
                meta_cache=meta_cache,
                read_errors=meta_errors,
            )
            if (
                outcome == "worktree"
                and owner_rec is not None
                and (owner_rec.repo, owner_rec.worktree_id) != (rec.repo, rec.worktree_id)
                and classify_worktree_ownership(owner_rec) == "session-bound"
            ):
                owner_ref = _format_owner_ref(owner_rec, rec.parent_session)
                conflict = _conflicting_controller_relation(
                    rec, target_owner_ref=owner_ref, target_session_id=rec.parent_session,
                )
                if conflict is not None:
                    findings.append(_bare_finding(
                        rec, kind="ambiguous-owner", target_session_id=rec.parent_session,
                        detail=f"parent_session {rec.parent_session} conflicts with existing controller ({conflict})",
                        evidence=cites,
                    ))
                else:
                    parent_session_candidates[(rec.repo, rec.worktree_id)] = (rec, owner_rec)
                    findings.append(_bare_finding(
                        rec, kind="parent-session-missing-owner", repairable=True,
                        target_owner_ref=owner_ref,
                        target_owner_creation_nonce=owner_rec.creation_nonce,
                        target_session_id=rec.parent_session,
                        detail=f"bare worktree has parent_session {rec.parent_session} bound to {desc}",
                        evidence=cites,
                    ))
            elif outcome == "worktree" and owner_rec is not None:
                findings.append(_bare_finding(
                    rec, kind="unresolved-bare", target_session_id=rec.parent_session,
                    detail=f"parent_session {rec.parent_session} points to {desc}, which is itself bare",
                    evidence=cites,
                ))
            elif outcome == "anchor":
                findings.append(_bare_finding(
                    rec, kind="anchor-hosted-parent-session", severity="info",
                    target_session_id=rec.parent_session,
                    detail=f"parent_session {rec.parent_session} ran in {desc} (not a session-bound worktree)",
                    evidence=cites,
                ))
            elif outcome == "ambiguous":
                findings.append(_bare_finding(
                    rec, kind="ambiguous-owner", target_session_id=rec.parent_session,
                    detail=f"parent_session {rec.parent_session} has {desc}",
                    evidence=cites,
                ))
            else:
                need_transcript_sweep.append(rec)
            continue

        need_transcript_sweep.append(rec)

    # 3. Deep bounded events*.jsonl sweep for unowned bare worktrees and parent-session candidates
    sweep_targets = [
        *need_transcript_sweep,
        *(rec for rec, _owner in parent_session_candidates.values()),
    ]
    sweep_matches, sweep_stats = sweep.sweep_events_for_targets(
        sweep_targets,
        session_state_dir=state_dir,
        max_sessions=max_sessions,
        max_files_per_session=max_files_per_session,
        max_bytes_per_file=max_bytes_per_file,
        max_total_bytes=max_total_bytes,
    )
    if meta_errors:
        sweep_stats.read_errors.extend(meta_errors)

    # Validate parent-session-missing-owner candidates against transcript sweep evidence
    # so explicit --owner-ref / --no-owner opt-outs or competing creations cannot be overridden.
    ps_overrides: dict[tuple[str, str], OwnershipFinding] = {}
    for key, (rec, expected_owner) in parent_session_candidates.items():
        per_session = sweep_matches.get(key, {})
        opt_cites: list[EvidenceCitation] = []
        conflict_cites: list[EvidenceCitation] = []
        for sid, tmatch in sorted(per_session.items()):
            if tmatch.disqualified_opt_out:
                opt_cites.extend(tmatch.citations)
                continue
            if tmatch.ambiguous_creation:
                conflict_cites.extend(tmatch.citations)
                continue
            if tmatch.corroborated_creation:
                cwd_conflict = any(
                    (ck := ownership.owner_of(inv_cwd))[0] == "anchor"
                    or (ck[0] == "worktree" and (ck[1], ck[2]) != (expected_owner.repo, expected_owner.worktree_id))
                    for inv_cwd in tmatch.corroborated_cwds
                )
                outcome, corr_owner, _cdesc, ccites = _resolve_session_owning_worktree(
                    sid, by_key=by_key, by_id=by_id, by_session=by_session, ownership=ownership,
                    session_state_dir=state_dir, meta_cache=meta_cache, read_errors=sweep_stats.read_errors,
                )
                if (
                    cwd_conflict or outcome != "worktree" or corr_owner is None
                    or (corr_owner.repo, corr_owner.worktree_id) != (expected_owner.repo, expected_owner.worktree_id)
                ):
                    conflict_cites.extend(tmatch.citations)
                    conflict_cites.extend(ccites)
        if opt_cites:
            ps_overrides[key] = _bare_finding(
                rec, kind="transcript-candidate-only", severity="info",
                target_session_id=rec.parent_session,
                detail="transcript evidence shows create invocation opted out or specified explicit --owner-ref (report-only)",
                evidence=opt_cites[:8], scan_complete=sweep_stats.complete,
            )
        elif conflict_cites:
            ps_overrides[key] = _bare_finding(
                rec, kind="ambiguous-owner",
                target_session_id=rec.parent_session,
                detail="transcript evidence contradicts or renders ambiguous parent_session ownership (report-only)",
                evidence=conflict_cites[:12], scan_complete=sweep_stats.complete,
            )
    if ps_overrides:
        findings = [
            ps_overrides.get((f.repo, f.worktree_id), f)
            if f.kind == "parent-session-missing-owner"
            else f
            for f in findings
        ]
    for rec in need_transcript_sweep:
        per_session = sweep_matches.get((rec.repo, rec.worktree_id), {})
        corroborated_owners: dict[tuple[str, str], tuple[tracking.WorktreeRecord, str, list[EvidenceCitation]]] = {}
        ambiguous_corroborated_cites: list[EvidenceCitation] = []
        advisory_cites: list[EvidenceCitation] = []
        opted_out_cites: list[EvidenceCitation] = []

        for sid, tmatch in sorted(per_session.items()):
            if tmatch.disqualified_opt_out:
                opted_out_cites.extend(tmatch.citations)
                continue
            outcome, owner_rec, _desc, owner_cites = _resolve_session_owning_worktree(
                sid,
                by_key=by_key,
                by_id=by_id,
                by_session=by_session,
                ownership=ownership,
                session_state_dir=state_dir,
                meta_cache=meta_cache,
                read_errors=sweep_stats.read_errors,
            )
            if tmatch.ambiguous_creation:
                ambiguous_corroborated_cites.extend(tmatch.citations)
                ambiguous_corroborated_cites.extend(owner_cites)
            elif tmatch.corroborated_creation:
                cwd_conflict = False
                if outcome == "worktree" and owner_rec is not None:
                    for inv_cwd in tmatch.corroborated_cwds:
                        cwd_kind, cwd_proj, cwd_name, _cwd_path = ownership.owner_of(inv_cwd)
                        if cwd_kind == "anchor" or (
                            cwd_kind == "worktree"
                            and (cwd_proj, cwd_name) != (owner_rec.repo, owner_rec.worktree_id)
                        ):
                            cwd_conflict = True
                            break
                if (
                    not cwd_conflict
                    and outcome == "worktree"
                    and owner_rec is not None
                    and (owner_rec.repo, owner_rec.worktree_id) != (rec.repo, rec.worktree_id)
                    and classify_worktree_ownership(owner_rec) == "session-bound"
                ):
                    key = (owner_rec.repo, owner_rec.worktree_id)
                    existing = corroborated_owners.get(key)
                    combined = [*tmatch.citations, *owner_cites]
                    if existing is None:
                        corroborated_owners[key] = (owner_rec, sid, combined)
                    else:
                        existing[2].extend(combined)
                else:
                    ambiguous_corroborated_cites.extend(tmatch.citations)
                    ambiguous_corroborated_cites.extend(owner_cites)
            else:
                advisory_cites.extend(tmatch.citations)
                advisory_cites.extend(owner_cites)

        if opted_out_cites:
            findings.append(_bare_finding(
                rec, kind="transcript-candidate-only", severity="info",
                detail="create invocation explicitly opted out of caller ownership (--no-owner/--system/--owner-ref)",
                evidence=opted_out_cites[:8], scan_complete=sweep_stats.complete,
            ))
        elif ambiguous_corroborated_cites:
            findings.append(_bare_finding(
                rec, kind="ambiguous-owner",
                detail="corroborated creation found in a session with ambiguous owner, execution CWD, or chained command context",
                evidence=ambiguous_corroborated_cites[:12], scan_complete=sweep_stats.complete,
            ))
        elif len(corroborated_owners) == 1 and sweep_stats.complete:
            owner_rec, sid, cites = next(iter(corroborated_owners.values()))
            owner_ref = _format_owner_ref(owner_rec, sid)
            conflict = _conflicting_controller_relation(
                rec, target_owner_ref=owner_ref, target_session_id=sid,
            )
            if conflict is not None:
                findings.append(_bare_finding(
                    rec, kind="ambiguous-owner", target_session_id=sid,
                    detail=f"transcript-corroborated owner conflicts with existing controller ({conflict})",
                    evidence=cites[:8], scan_complete=True,
                ))
            else:
                findings.append(_bare_finding(
                    rec, kind="transcript-corroborated-owner", repairable=True,
                    target_owner_ref=owner_ref,
                    target_owner_creation_nonce=owner_rec.creation_nonce,
                    target_session_id=sid,
                    detail=(
                        f"complete events*.jsonl sweep corroborated creation by "
                        f"{owner_rec.repo}/{owner_rec.worktree_id} (session {sid})"
                    ),
                    evidence=cites[:8], scan_complete=True,
                ))
        elif len(corroborated_owners) > 1:
            names = ", ".join(sorted(f"{p}/{w}" for p, w in corroborated_owners))
            all_cites = [c for _, _, clist in corroborated_owners.values() for c in clist]
            findings.append(_bare_finding(
                rec, kind="ambiguous-owner",
                detail=f"multiple competing corroborated owner worktrees found: {names}",
                evidence=all_cites[:12], scan_complete=sweep_stats.complete,
            ))
        elif corroborated_owners and not sweep_stats.complete:
            owner_rec, sid, cites = next(iter(corroborated_owners.values()))
            findings.append(_bare_finding(
                rec, kind="transcript-candidate-only",
                target_owner_ref=_format_owner_ref(owner_rec, sid),
                target_session_id=sid,
                detail=(
                    "candidate owner found in truncated/incomplete transcript scan; "
                    "auto-fix refused until a complete scan confirms uniqueness"
                ),
                evidence=cites[:8], scan_complete=False,
            ))
        elif advisory_cites:
            findings.append(_bare_finding(
                rec, kind="transcript-candidate-only", severity="info",
                detail="transcript mentions found without canonical creation corroboration (report-only)",
                evidence=advisory_cites[:8], scan_complete=sweep_stats.complete,
            ))
        else:
            findings.append(_bare_finding(
                rec, kind="unresolved-bare",
                detail="bare worktree has no owner_ref and no corroborating session-state evidence",
                scan_complete=sweep_stats.complete,
            ))

    # Downgrade any transcript-dependent repair candidate if sweep/metadata reads were incomplete
    if not sweep_stats.complete:
        findings = [
            replace(
                f,
                kind="transcript-candidate-only",
                severity="warning",
                repairable=False,
                detail="candidate owner found in incomplete transcript/metadata sweep; auto-fix refused",
                scan_complete=False,
            )
            if f.kind in ("transcript-corroborated-owner", "parent-session-missing-owner")
            else f
            for f in findings
        ]

    # 4. Duplicate occupied head sessions across non-archived worktrees
    head_groups: dict[str, list[tracking.WorktreeRecord]] = {}
    for rec in all_records:
        if rec.resolved_head_session:
            head_groups.setdefault(rec.resolved_head_session, []).append(rec)

    selected_keys = {(rec.repo, rec.worktree_id) for rec in selected}
    for sid, claimants in sorted(head_groups.items()):
        if len(claimants) < 2 or not any((rec.repo, rec.worktree_id) in selected_keys for rec in claimants):
            continue
        outcome, winner, desc, cites = _resolve_session_owning_worktree(
            sid, by_key=by_key, by_id=by_id, by_session={}, ownership=ownership,
            session_state_dir=state_dir, meta_cache=meta_cache, read_errors=meta_errors,
        )
        for rec in claimants:
            if (rec.repo, rec.worktree_id) not in selected_keys:
                continue
            if outcome == "worktree" and winner is not None and (winner.repo, winner.worktree_id) == (rec.repo, rec.worktree_id):
                continue
            can_fix = bool(
                outcome == "worktree" and winner is not None
                and (winner.repo, winner.worktree_id) != (rec.repo, rec.worktree_id)
                and rec.worktree_path and _has_proven_foreign_workspace(rec, sid, ownership, state_dir)
            )
            reason_txt = (
                f"workspace evidence proves {winner.worktree_id} owns it"
                if can_fix and winner is not None
                else f"owner cannot be positively disambiguated ({desc})"
            )
            findings.append(OwnershipFinding(
                worktree_id=rec.worktree_id, repo=rec.repo, status=rec.status,
                ownership_class="session-bound", kind="duplicate-occupied-head",
                severity="error", repairable=can_fix, target_session_id=sid,
                winning_worktree_id=winner.worktree_id if winner is not None else None,
                detail=f"head session {sid} is claimed by multiple worktrees; {reason_txt}",
                evidence=tuple(cites[:6]),
            ))

    return findings, summary, sweep_stats


def _has_proven_foreign_workspace(
    record: tracking.WorktreeRecord,
    session_id: str,
    ownership: session_cwd_guard.OwnershipSnapshot,
    session_state_dir: Path,
) -> bool:
    recorded_cwd = session_cwd_guard._read_workspace_cwd(
        session_id, session_state_dir=session_state_dir,
    )
    if not recorded_cwd:
        return False
    is_foreign, _detail = session_cwd_guard.cwd_matches_foreign_checkout(
        recorded_cwd,
        target_project=record.repo or cfg.active_project() or None,
        target_worktree_id=record.worktree_id,
        target_worktree_path=record.worktree_path,
        snapshot=ownership,
    )
    return is_foreign


def resolve_session_owner_ref(
    session_id: str | None,
    *,
    invocation_cwd: Path | None = None,
    session_state_dir: Path | None = None,
) -> str | None:
    """Resolve a calling session's owning local worktree ref as a creation fallback.

    Used ONLY when ``--owner-ref`` is omitted and CWD did not positively
    identify a worktree or singleton anchor. Never overrides a CWD that
    positively belongs to a distinct tracked worktree or repository anchor.
    """
    if not _safe_session_id(session_id):
        return None
    assert session_id is not None
    meta_errors: list[str] = []
    meta = read_session_metadata(
        session_id,
        session_state_dir=session_state_dir,
        read_errors=meta_errors,
    )
    if meta is None or meta_errors:
        return None
    try:
        ownership = session_cwd_guard.build_ownership_snapshot(cfg.active_project() or None)
    except Exception:
        return None
    if invocation_cwd is not None:
        cwd_kind, _proj, _name, _path = ownership.owner_of(str(invocation_cwd))
        if cwd_kind in ("worktree", "anchor"):
            return None

    candidates: set[tuple[str, str]] = set()
    if meta.binding_project and meta.binding_worktree_id:
        candidates.add((meta.binding_project, meta.binding_worktree_id))
    if meta.workspace_cwd:
        ws_kind, ws_proj, ws_name, _ws_path = ownership.owner_of(meta.workspace_cwd)
        if ws_kind == "worktree" and ws_proj and ws_name:
            candidates.add((ws_proj, ws_name))
        elif ws_kind == "anchor":
            return None

    if len(candidates) != 1:
        return None
    owner_project, owner_wt_id = next(iter(candidates))
    if meta.binding_worktree_dir:
        b_kind, b_proj, b_name, _b_path = ownership.owner_of(meta.binding_worktree_dir)
        if b_kind == "anchor":
            return None
        if b_kind == "worktree" and ((b_proj and b_proj != owner_project) or b_name != owner_wt_id):
            return None
    try:
        owner_yaml = cfg.project_dir(owner_project) / "worktrees" / f"{owner_wt_id}.yaml"
        if not owner_yaml.is_file() or _is_reparse_or_symlink(owner_yaml):
            return None
        owner_rec = tracking.load_record(owner_yaml)
        if owner_rec.status == "archived" or classify_worktree_ownership(owner_rec) != "session-bound":
            return None
        if (
            meta.binding_creation_nonce
            and owner_rec.creation_nonce
            and meta.binding_creation_nonce != owner_rec.creation_nonce
        ):
            return None
        owner_cfg = cfg.load_config(project=owner_project)
        machine = worktree_identity.reference_machine(
            owner_cfg, owner_wt_id, project=owner_project,
        )
        return tracking.format_claim_ref(machine, owner_project, owner_wt_id, session_id)
    except Exception:
        return None
