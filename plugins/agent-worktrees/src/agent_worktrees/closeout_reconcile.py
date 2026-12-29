"""Targeted closeout reconciliation for finalized and at-rest worktrees.

Provides ``agent-worktrees doctor --reconcile-closeout`` (report-only by
default; opt-in ``--fix``) to safely settle residual local blockers once
positive closeout and inactivity evidence is verified under per-record locks:

1. **Alias-equivalent finalized self-session claims** — releases grouped
   duplicate self-session claims on ``finalized`` records when every machine
   key is a proven local alias for this execution space, zero claims in the
   group are opaque/producer-owned/reserved, liveness probes confirm no active
   process/mux, and session expiry, explicit conclusion, or verified absent
   session directory is established.
2. **Cached terminal PR claims** — delegates to
   :func:`terminal_claim_reconcile.release_cached_terminal_pr_claims`.
3. **Settled local child ``worktree:`` claims** — settles an outbound local
   worktree claim once the target child record is positively verified
   finalized/archived, clean, follow-up-free, handoff-free, obligation-free,
   and inactive under deterministic dual-record locks.
4. **Terminal local controller relations** — ends an active worktree
   controller relation via :func:`tracking_controller_relations.end_controller_relation`
   once the controller worktree is positively verified finalized/archived and
   inactive under deterministic dual-record locks.

Also exposes :func:`target_worktree_is_proven_local` so :mod:`prune` does not
misclassify a local legacy-hostname worktree claim as cross-machine (``XM1``).
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from contextlib import ExitStack
import copy
from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Any

from . import config as cfg
from . import (
    closeout_locality,
    execution_spaces,
    obligations,
    output,
    session_lease,
    session_liveness,
    sessions,
    terminal_claim_reconcile,
    tracking,
    tracking_claims,
    tracking_controller_relations as ctrl,
)
from .closeout_locality import (
    clear_locality_cache as clear_locality_cache,
    is_proven_local_machine_alias as is_proven_local_machine_alias,
    is_reparse_or_symlink as _is_reparse_or_symlink,
    load_all_local_records as _load_all_local_records,
    local_record_path as _local_record_path,
    paired_claim_clearable as _paired_claim_clearable,
    safe_token as _safe_token,
    target_worktree_is_proven_local as target_worktree_is_proven_local,
)

SCHEMA = "agent-worktrees.closeout-reconcile.v1"
_OTHER_PASSES = (
    "agenda", "agenda_source_home", "agenda_export_home", "agenda_lane",
    "agenda_store_id", "agenda_operation_id", "agenda_expected_revision",
    "stitch_ownership", "worktree_id", "stitch_max_sessions", "stitch_max_bytes_mb",
    "repair_orphaned_owner", "repair_foreign_session", "session_id", "new_head",
    "recovery_report", "repair_machine_record", "from_machine", "to_machine",
    "guest_distribution", "repair_creation", "seed_id", "repair_record",
    "bound_agent_end_field", "gc_sessions", "prune_pivots", "apply_daemon_health",
)


@dataclass(frozen=True)
class CloseoutFinding:
    """One closeout-reconciliation finding for a local worktree record."""

    worktree_id: str
    repo: str
    status: str
    kind: str
    repairable: bool
    detail: str
    target_ref: str | None = None
    session_id: str | None = None
    claim_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_id": self.worktree_id, "repo": self.repo, "status": self.status,
            "kind": self.kind, "repairable": self.repairable, "detail": self.detail,
            "target_ref": self.target_ref, "session_id": self.session_id,
            "claim_refs": list(self.claim_refs),
        }


def add_doctor_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--reconcile-closeout",
        action="store_true",
        dest="reconcile_closeout",
        help="Audit finalized/at-rest worktrees for residual alias-equivalent "
        "self-session claims, cached terminal PR claims, settled local child "
        "worktree claims, and terminal controller relations (report-only by "
        "default; combine with --fix to settle proven items).",
    )
    parser.add_argument(
        "--closeout-worktree",
        metavar="WORKTREE_ID",
        default=None,
        help="With --reconcile-closeout: inspect or reconcile one exact worktree ID.",
    )


def _claim_reserved_or_unverifiable(
    record: tracking.WorktreeRecord,
    claim: tracking_claims.ResourceClaim,
) -> bool:
    if claim.handoff_bundle:
        return True
    try:
        return bool(tracking_claims.claim_handoff_reservation(record, claim))
    except Exception:
        return True


def _verified_absent_inactive_sessions(
    record: tracking.WorktreeRecord,
    *,
    session_state_dir: Path,
) -> tuple[frozenset[str], dict[str, bool]]:
    state_dir_readable = _session_state_dir_readable(session_state_dir)
    absent_dirs: dict[str, bool] = {}
    proven_absent_inactive: set[str] = set()
    for reg in record.sessions or ():
        if not reg.session_id:
            continue
        is_absent = _session_dir_positively_absent(
            reg.session_id,
            session_state_dir=session_state_dir,
            state_dir_readable=state_dir_readable,
        )
        absent_dirs[reg.session_id] = is_absent
        if is_absent:
            ok_dead, _why = _session_positively_inactive(
                reg.session_id, dir_absent=True, entry=reg,
            )
            if ok_dead:
                proven_absent_inactive.add(reg.session_id)
    return frozenset(proven_absent_inactive), absent_dirs


def _worktree_positively_inactive(
    record: tracking.WorktreeRecord,
    *,
    verified_absent_session_ids: frozenset[str] = frozenset(),
    session_state_dir: Path | None = None,
    live_scan_cache: dict[Path, tuple[bool, set[str], set[str]]] | None = None,
) -> tuple[bool, str]:
    if record.sessions is None:
        return False, "session registry is unindexed (sessions=None)"
    if (
        getattr(record, "session_backend_opaque", False)
        or getattr(record, "execution_leg_opaque", False)
    ):
        return False, "worktree has opaque hosted session metadata"
    leg = tracking.derive_execution_leg(record)
    if leg is not None and leg.state in {"active", "unknown"}:
        return False, f"worktree has {leg.state} hosted session"
    state_dir = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    unreg_live, unreg_reason = closeout_locality.has_unregistered_live_session(
        record, session_state_dir=state_dir, scan_cache=live_scan_cache,
    )
    if unreg_live:
        return False, unreg_reason
    absent_ids = verified_absent_session_ids
    if not absent_ids and session_state_dir is not None and record.sessions:
        absent_ids, _ = _verified_absent_inactive_sessions(
            record, session_state_dir=session_state_dir,
        )
    for entry in record.sessions:
        if entry.session_id in absent_ids:
            continue
        sess_ok, sess_reason = _session_positively_inactive(
            entry.session_id, dir_absent=False, entry=entry,
        )
        if not sess_ok:
            return False, sess_reason
    try:
        live = sessions.verify_worktree_active(record, strict=True)
    except Exception as exc:
        return False, f"liveness probe failed: {exc}"
    if live.active:
        return False, "worktree has active session/mux process"
    if getattr(live, "mux_live", False):
        return False, "worktree has live mux shell"
    if live.probes_ok:
        return True, ""
    if not getattr(live, "mux_probe_ok", True):
        return False, "mux presence probe unavailable"
    if absent_ids and record.sessions:
        remaining = [
            entry for entry in record.sessions
            if entry.session_id not in absent_ids
        ]
        if len(remaining) < len(record.sessions):
            filtered = copy.copy(record)
            filtered.sessions = remaining
            try:
                rechecked = sessions.verify_worktree_active(filtered, strict=True)
            except Exception as exc:
                return False, f"filtered liveness probe failed: {exc}"
            if rechecked.active:
                return False, "worktree has active session/mux process"
            if getattr(rechecked, "mux_live", False):
                return False, "worktree has live mux shell"
            if rechecked.probes_ok:
                return True, ""
    return False, "liveness probes incomplete"


def _recorded_pid_positively_dead(
    entry: tracking.SessionEntry | None,
) -> tuple[bool, str]:
    """Verify any recorded ``SessionEntry.pid`` is provably not a live Copilot process."""
    if entry is None or entry.pid is None:
        return True, ""
    if not isinstance(entry.pid, int) or entry.pid <= 0:
        return False, f"session {entry.session_id} has invalid recorded PID {entry.pid!r}"
    try:
        pid_state = session_liveness.copilot_pid_state(entry.pid)
    except Exception as exc:
        return False, f"session {entry.session_id} recorded PID {entry.pid} probe failed: {exc}"
    if pid_state is False:
        return True, ""
    if pid_state is True:
        return False, f"session {entry.session_id} recorded PID {entry.pid} is still live"
    return False, f"session {entry.session_id} recorded PID {entry.pid} liveness is unverifiable"


def _session_positively_inactive(
    session_id: str,
    *,
    dir_absent: bool = False,
    entry: tracking.SessionEntry | None = None,
) -> tuple[bool, str]:
    pid_dead, pid_reason = _recorded_pid_positively_dead(entry)
    if not pid_dead:
        return False, pid_reason
    try:
        verdict = session_liveness.session_liveness(session_id)
    except Exception as exc:
        return False, f"session liveness check failed: {exc}"
    status = str(verdict if isinstance(verdict, str) else getattr(verdict, "state", "") or "").strip().lower()
    if status == "dead":
        return True, ""
    if status == "unknown" and dir_absent:
        return True, ""
    return False, f"session {session_id} liveness is {status or 'unknown'!r}"


def _session_state_dir_readable(session_state_dir: Path) -> bool:
    """Bounded O(1) readability probe for ``session_state_dir`` without full enumeration."""
    if not session_state_dir.is_dir() or _is_reparse_or_symlink(session_state_dir):
        return False
    try:
        with os.scandir(session_state_dir) as entries:
            next(entries, None)
    except OSError:
        return False
    return True


def _session_dir_positively_absent(
    session_id: str,
    *,
    session_state_dir: Path,
    state_dir_readable: bool | None = None,
) -> bool:
    if not _safe_token(session_id):
        return False
    if state_dir_readable is None:
        if not _session_state_dir_readable(session_state_dir):
            return False
    elif not state_dir_readable:
        return False
    target = session_state_dir / session_id
    try:
        target.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _finalized_self_session_groups(
    record: tracking.WorktreeRecord,
    *,
    session_state_dir: Path,
    now: float | None = None,
    target_session_id: str | None = None,
    live_scan_cache: dict[Path, tuple[bool, set[str], set[str]]] | None = None,
) -> list[tuple[str, list[tracking_claims.ResourceClaim], bool, str]]:
    """Return ``(session_id, claims, repairable, reason)`` for finalized self-session groups."""
    if record.status != "finalized":
        return []
    grouped: dict[str, list[tracking_claims.ResourceClaim]] = {}
    for claim in record.resources:
        if claim.kind != "session" or not (claim.is_live or claim.is_unsettled):
            continue
        parsed = tracking.parse_claim_ref(claim.ref)
        if (
            parsed is None
            or not parsed.is_qualified
            or not parsed.session
            or parsed.project != record.repo
            or parsed.worktree_id != record.worktree_id
        ):
            continue
        if target_session_id is not None and parsed.session != target_session_id:
            continue
        if record.session_entry(parsed.session) is None:
            continue
        grouped.setdefault(parsed.session, []).append(claim)

    results: list[tuple[str, list[tracking_claims.ResourceClaim], bool, str]] = []
    if not grouped:
        return results

    verified_absent_ids, absent_dirs = _verified_absent_inactive_sessions(
        record, session_state_dir=session_state_dir,
    )
    # Run the whole-worktree liveness probe ONCE for all groups on this record.
    wt_inactive, wt_reason = _worktree_positively_inactive(
        record,
        verified_absent_session_ids=verified_absent_ids,
        session_state_dir=session_state_dir,
        live_scan_cache=live_scan_cache,
    )

    for sid, claims in sorted(grouped.items()):
        # Group-atomic safety: any opaque, producer-owned, reserved/unverifiable, or non-alias claim vetoes the whole group.
        if any(
            c.metadata_opaque or c.has_producer or _claim_reserved_or_unverifiable(record, c)
            for c in claims
        ):
            results.append((sid, claims, False, "group contains opaque, producer-owned, or reserved/unverifiable claim"))
            continue
        non_local = [
            c.ref for c in claims
            if (p := tracking.parse_claim_ref(c.ref)) is None
            or not p.machine
            or not is_proven_local_machine_alias(p.machine, record)
        ]
        if non_local:
            results.append((sid, claims, False, f"unproven machine alias in claim(s): {', '.join(non_local)}"))
            continue
        entry = record.session_entry(sid)
        dir_absent = absent_dirs.get(sid, False)
        sess_inactive, sess_reason = _session_positively_inactive(
            sid, dir_absent=dir_absent, entry=entry,
        )
        if not sess_inactive:
            results.append((sid, claims, False, sess_reason))
            continue
        if not wt_inactive:
            results.append((sid, claims, False, wt_reason))
            continue

        concluded = entry is not None and entry.state in tracking._CONCLUDED_SESSION_STATES
        all_expired = all(
            session_lease.session_expired(sid, session_lease.ttl_for(record, c.state), now=now) is True
            for c in claims
        )
        if concluded and entry is not None:
            results.append((sid, claims, True, f"finalized self-session {sid} is {entry.state} and inactive"))
        elif all_expired:
            results.append((sid, claims, True, f"finalized self-session {sid} lease expired and inactive"))
        elif dir_absent:
            results.append((sid, claims, True, f"finalized self-session {sid} directory absent and inactive"))
        else:
            results.append((sid, claims, False, f"finalized self-session {sid} is neither expired, concluded, nor absent"))
    return results


def _child_positively_at_rest(
    child: tracking.WorktreeRecord,
    *,
    session_state_dir: Path | None = None,
    live_scan_cache: dict[Path, tuple[bool, set[str], set[str]]] | None = None,
) -> tuple[bool, str]:
    if child.status not in ("finalized", "archived"):
        return False, f"child status is {child.status!r}, not finalized/archived"
    if tracking_claims.effective_open_follow_up_count(child) > 0:
        return False, "child has open follow-up(s)"
    if any(h.state == "pending" for h in (child.handoffs or ())):
        return False, "child has pending handoff(s)"
    if any(
        (c.is_live or c.is_unsettled)
        and not closeout_locality.is_proven_local_self_session_claim(
            child, c, is_reserved=_claim_reserved_or_unverifiable,
        )
        for c in (child.resources or ())
    ):
        return False, "child holds held/unsettled non-self or protected claim(s)"
    for pr in child.prs or ():
        st = (pr.state or "").strip().lower()
        if st in ("closed", "abandoned"):
            continue
        if st == "merged" and getattr(pr, "provider_confirmed_terminal", False):
            continue
        return False, "child has non-terminal or unconfirmed tracked PR(s)"
    inactive, reason = _worktree_positively_inactive(
        child, session_state_dir=session_state_dir, live_scan_cache=live_scan_cache,
    )
    if not inactive:
        return False, reason
    if child.worktree_path:
        wt_path = Path(child.worktree_path)
        try:
            wt_info = wt_path.lstat()
        except FileNotFoundError:
            wt_info = None
        except OSError as exc:
            return False, f"cannot inspect child checkout: {exc}"
        if wt_info is not None:
            if (
                stat.S_ISLNK(wt_info.st_mode)
                or getattr(wt_info, "st_file_attributes", 0) & closeout_locality._FILE_ATTRIBUTE_REPARSE_POINT
                or not stat.S_ISDIR(wt_info.st_mode)
            ):
                return False, "child checkout path is not a regular directory"
            clean_ok, clean_reason = closeout_locality.checkout_strictly_clean(child.worktree_path)
            if not clean_ok:
                return False, clean_reason
    return True, f"child {child.repo}/{child.worktree_id} is {child.status}, clean, and inactive"


def _controller_positively_terminal(
    controller: tracking.WorktreeRecord,
    child: tracking.WorktreeRecord,
    *,
    session_state_dir: Path | None = None,
    live_scan_cache: dict[Path, tuple[bool, set[str], set[str]]] | None = None,
) -> tuple[bool, str]:
    if controller.status not in ("finalized", "archived"):
        return False, f"controller status is {controller.status!r}"
    if any(h.state == "pending" for h in (controller.handoffs or ())):
        return False, "controller has pending handoff(s)"
    for claim in controller.resources or ():
        if claim.kind != "worktree" or not (claim.is_live or claim.is_unsettled):
            continue
        parsed = tracking.parse_claim_ref(claim.ref)
        if parsed is None or parsed.worktree_id != child.worktree_id:
            continue
        same_project = (
            parsed.project == child.repo
            or (parsed.project is None and controller.repo == child.repo)
        )
        if same_project:
            return False, "controller still holds a live outbound claim on this child"
    inactive, reason = _worktree_positively_inactive(
        controller, session_state_dir=session_state_dir, live_scan_cache=live_scan_cache,
    )
    if not inactive:
        return False, reason
    return True, f"controller {controller.repo}/{controller.worktree_id} is {controller.status} and inactive"


def _eligible_cached_terminal_pr_claims(
    record: tracking.WorktreeRecord,
) -> list[tracking_claims.ResourceClaim]:
    """Return unambiguous, live, unprotected PR claims backed by provider-confirmed terminal PRs."""
    terminal_ids = terminal_claim_reconcile._terminal_pr_identities(record)
    if not terminal_ids:
        return []
    ref_counts: dict[str, int] = {}
    for c in record.resources:
        ref_counts[c.ref] = ref_counts.get(c.ref, 0) + 1
    return [
        c for c in record.resources
        if c.kind == "pr"
        and c.is_live
        and ref_counts.get(c.ref, 0) == 1
        and not c.metadata_opaque
        and not c.has_producer
        and not _claim_reserved_or_unverifiable(record, c)
        and tracking_claims.decanonicalize_ref(c.ref, expected_kinds=frozenset({"pr"}))
        .strip().rstrip("/").lower() in terminal_ids
    ]


def audit_closeout(
    records: Iterable[tracking.WorktreeRecord],
    *,
    worktree_id: str | None = None,
    session_state_dir: Path | None = None,
    now: float | None = None,
) -> list[CloseoutFinding]:
    """Read-only closeout audit across local non-archived records."""
    state_dir = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    selected = [
        rec for rec in records
        if rec.status != "archived" and (worktree_id is None or rec.worktree_id == worktree_id)
    ]
    findings: list[CloseoutFinding] = []
    live_scan_cache: dict[Path, tuple[bool, set[str], set[str]]] = {}

    for rec in selected:
        # 1. Finalized self-session claim groups
        for sid, claims, repairable, reason in _finalized_self_session_groups(
            rec, session_state_dir=state_dir, now=now, live_scan_cache=live_scan_cache,
        ):
            findings.append(
                CloseoutFinding(
                    worktree_id=rec.worktree_id,
                    repo=rec.repo,
                    status=rec.status,
                    kind="finalized-self-session-claims",
                    repairable=repairable,
                    detail=reason,
                    session_id=sid,
                    claim_refs=tuple(c.ref for c in claims),
                )
            )

        # 2. Cached terminal PR claims (provider-confirmed and unprotected only)
        stale_prs = [c.ref for c in _eligible_cached_terminal_pr_claims(rec)]
        if stale_prs:
            findings.append(
                CloseoutFinding(
                    worktree_id=rec.worktree_id,
                    repo=rec.repo,
                    status=rec.status,
                    kind="cached-terminal-pr-claims",
                    repairable=True,
                    detail=f"{len(stale_prs)} live PR claim(s) backed by provider-confirmed terminal PR(s)",
                    claim_refs=tuple(stale_prs),
                )
            )

        # 3. Settled local child worktree claims (include held at-rest claims too)
        for claim in rec.resources:
            if claim.kind != "worktree" or not (claim.is_live or claim.is_unsettled):
                continue
            if claim.metadata_opaque or claim.has_producer or _claim_reserved_or_unverifiable(rec, claim):
                continue
            parsed = tracking.parse_claim_ref(claim.ref)
            if parsed is None or not target_worktree_is_proven_local(parsed, rec):
                continue
            child_path = _local_record_path(parsed.project, parsed.worktree_id)
            if child_path is None or not child_path.is_file() or _is_reparse_or_symlink(child_path):
                continue
            try:
                child = tracking.load_record(child_path, copy_result=False)
            except Exception:
                continue
            if child.repo != parsed.project or child.worktree_id != parsed.worktree_id:
                continue
            pair_ok, _pair_err = _paired_claim_clearable(rec, claim.ref)
            if not pair_ok:
                continue
            at_rest, reason = _child_positively_at_rest(
                child, session_state_dir=state_dir, live_scan_cache=live_scan_cache,
            )
            if at_rest:
                findings.append(
                    CloseoutFinding(
                        worktree_id=rec.worktree_id,
                        repo=rec.repo,
                        status=rec.status,
                        kind="settled-child-worktree-claim",
                        repairable=True,
                        detail=reason,
                        target_ref=claim.ref,
                        claim_refs=(claim.ref,),
                    )
                )

        # 4. Terminal local controller relations
        if not rec.controller_metadata_opaque:
            for relation in rec.controllers or ():
                if relation.state != "active" or relation.kind != "worktree" or not relation.controller_ref:
                    continue
                parsed = tracking.parse_claim_ref(relation.controller_ref)
                if parsed is None or not target_worktree_is_proven_local(parsed, rec):
                    continue
                ctrl_path = _local_record_path(parsed.project, parsed.worktree_id)
                if ctrl_path is None or not ctrl_path.is_file() or _is_reparse_or_symlink(ctrl_path):
                    continue
                try:
                    controller = tracking.load_record(ctrl_path, copy_result=False)
                except Exception:
                    continue
                if controller.repo != parsed.project or controller.worktree_id != parsed.worktree_id:
                    continue
                term_ok, reason = _controller_positively_terminal(
                    controller, rec, session_state_dir=state_dir, live_scan_cache=live_scan_cache,
                )
                if term_ok:
                    findings.append(
                        CloseoutFinding(
                            worktree_id=rec.worktree_id,
                            repo=rec.repo,
                            status=rec.status,
                            kind="terminal-controller-relation",
                            repairable=True,
                            detail=reason,
                            target_ref=relation.controller_ref,
                            session_id=relation.controller_session_id,
                        )
                    )

    return findings


def _write_backup_and_audit(
    yaml_path: Path, original_bytes: bytes, *, action: str, detail: str, worktree_id: str,
) -> dict[str, str]:
    return closeout_locality.write_backup_and_audit(
        yaml_path, original_bytes, schema=SCHEMA, action=action, detail=detail, worktree_id=worktree_id,
    )


def _lock_ordered(stack: ExitStack, *paths: Path) -> None:
    ordered = sorted({p.resolve() for p in paths}, key=lambda p: os.path.normcase(str(p)))
    for lock_target in ordered:
        stack.enter_context(tracking._RecordLock(lock_target, require_sidecar=True))


def _record_fence(record: tracking.WorktreeRecord) -> tuple[Any, ...]:
    sessions_key = (
        None
        if record.sessions is None
        else tuple(
            (
                s.session_id, s.state, s.pid, s.started_at, s.ended_at, s.pane_id, s.relation_revision,
                tuple(
                    (a.ordinal, a.started_at, a.start_source, a.ended_at, a.end_source, a.source_identity, a.end_reason, a.source_ambiguous)
                    for a in (s.activations or ())
                ),
            )
            for s in record.sessions
        )
    )
    return (
        record.repo, record.worktree_id, record.worktree_path, record.status,
        record.creation_nonce, record.lifecycle_revision, record.controller_revision,
        record.pair_id, record.pair_role, record.pair_ref, record.pair_kind,
        record.follow_up, tracking_claims.effective_open_follow_up_count(record), sessions_key,
        getattr(record, "session_backend", None), getattr(record, "execution_leg", None),
        bool(getattr(record, "session_backend_opaque", False)), bool(getattr(record, "execution_leg_opaque", False)),
        tuple((c.kind, c.ref, c.state, c.metadata_opaque, c.has_producer, c.handoff_bundle) for c in (record.resources or ())),
        tuple((h.state, h.predecessor, h.successor) for h in (record.handoffs or ())),
        tuple((p.pr_id, p.state, p.pr_revision, bool(getattr(p, "provider_confirmed_terminal", False))) for p in (record.prs or ())),
    )


def _unapplied(finding: CloseoutFinding, reason: str, wid: str | None = None) -> dict[str, Any]:
    return {"worktree_id": wid or finding.worktree_id, "kind": finding.kind, "applied": False, "reason": reason}


def _apply_finding(
    finding: CloseoutFinding,
    *,
    yaml_path: Path,
    session_state_dir: Path,
    now: float | None = None,
) -> dict[str, Any]:
    if finding.kind == "finalized-self-session-claims" and finding.session_id:
        return _apply_self_session_batch(
            [finding], yaml_path=yaml_path, session_state_dir=session_state_dir, now=now,
        )[0]

    if finding.kind == "cached-terminal-pr-claims":
        pre = tracking.load_record(yaml_path)
        try:
            receiving_cfg = execution_spaces.project_record_config(pre)
        except execution_spaces.ExecutionSpaceError as exc:
            return _unapplied(finding, str(exc))
        with tracking._RecordLock(yaml_path, require_sidecar=True):
            rec = tracking.load_record(yaml_path)
            if rec.repo != pre.repo or rec.worktree_id != pre.worktree_id:
                return _unapplied(finding, "record identity changed during observation", rec.worktree_id)
            try:
                execution_spaces.require_record_mutation(rec, receiving_cfg)
            except execution_spaces.ExecutionSpaceError as exc:
                return _unapplied(finding, str(exc))
            eligible = _eligible_cached_terminal_pr_claims(rec)
            if not eligible:
                return _unapplied(finding, "no eligible terminal PR claims remained", rec.worktree_id)
            original = yaml_path.read_bytes()
            released: list[str] = []
            for claim in eligible:
                claim.state = obligations.RELEASED
                released.append(claim.ref)
            audit = _write_backup_and_audit(
                yaml_path, original, action=finding.kind,
                detail=f"release cached terminal PR claim(s): {', '.join(released)}",
                worktree_id=rec.worktree_id,
            )
            tracking.save_record(rec, yaml_path)
            return {"worktree_id": rec.worktree_id, "kind": finding.kind, "applied": True, "released": released, **audit}

    if finding.kind == "settled-child-worktree-claim" and finding.target_ref:
        parsed = tracking.parse_claim_ref(finding.target_ref)
        child_path = _local_record_path(parsed.project, parsed.worktree_id) if parsed else None
        if parsed is None or child_path is None or not child_path.is_file() or _is_reparse_or_symlink(child_path):
            return _unapplied(finding, "child record absent")
        pre_parent = tracking.load_record(yaml_path)
        pre_child = tracking.load_record(child_path)
        if pre_child.repo != parsed.project or pre_child.worktree_id != parsed.worktree_id:
            return _unapplied(finding, "child ledger identity mismatch")
        if not target_worktree_is_proven_local(parsed, pre_parent, use_cache=False):
            return _unapplied(finding, "child target is no longer proven local")
        pair_ok, pair_err = _paired_claim_clearable(pre_parent, finding.target_ref)
        if not pair_ok:
            return _unapplied(finding, pair_err)
        try:
            receiving_cfg = execution_spaces.project_record_config(pre_parent)
        except execution_spaces.ExecutionSpaceError as exc:
            return _unapplied(finding, str(exc))
        at_rest, reason = _child_positively_at_rest(pre_child, session_state_dir=session_state_dir)
        if not at_rest:
            return _unapplied(finding, reason)
        parent_fence, child_fence = _record_fence(pre_parent), _record_fence(pre_child)
        with ExitStack() as stack:
            _lock_ordered(stack, yaml_path, child_path)
            rec = tracking.load_record(yaml_path)
            child = tracking.load_record(child_path)
            if child.repo != parsed.project or child.worktree_id != parsed.worktree_id:
                return _unapplied(finding, "child ledger identity mismatch", rec.worktree_id)
            if _record_fence(rec) != parent_fence or _record_fence(child) != child_fence:
                return _unapplied(finding, "parent or child record changed during observation", rec.worktree_id)
            try:
                execution_spaces.require_record_mutation(rec, receiving_cfg)
            except execution_spaces.ExecutionSpaceError as exc:
                return _unapplied(finding, str(exc))
            target_claims = [
                c for c in rec.resources
                if c.kind == "worktree" and c.ref == finding.target_ref and (c.is_live or c.is_unsettled)
                and not (c.metadata_opaque or c.has_producer or _claim_reserved_or_unverifiable(rec, c))
            ]
            if not target_claims:
                return _unapplied(finding, "claim already settled", rec.worktree_id)
            original = yaml_path.read_bytes()
            audit = _write_backup_and_audit(
                yaml_path, original, action=finding.kind,
                detail=f"settle local child worktree claim {finding.target_ref}",
                worktree_id=rec.worktree_id,
            )
            for claim in target_claims:
                claim.state = obligations.RELEASED
            tracking.save_record(rec, yaml_path)
            return {"worktree_id": rec.worktree_id, "kind": finding.kind, "applied": True, "target_ref": finding.target_ref, **audit}

    if finding.kind == "terminal-controller-relation" and finding.target_ref:
        parsed = tracking.parse_claim_ref(finding.target_ref)
        ctrl_path = _local_record_path(parsed.project, parsed.worktree_id) if parsed else None
        if parsed is None or ctrl_path is None or not ctrl_path.is_file() or _is_reparse_or_symlink(ctrl_path):
            return _unapplied(finding, "controller record absent")
        pre_child = tracking.load_record(yaml_path)
        pre_ctrl = tracking.load_record(ctrl_path)
        if pre_ctrl.repo != parsed.project or pre_ctrl.worktree_id != parsed.worktree_id:
            return _unapplied(finding, "controller ledger identity mismatch")
        if not target_worktree_is_proven_local(parsed, pre_child, use_cache=False):
            return _unapplied(finding, "controller target is no longer proven local")
        try:
            receiving_cfg = execution_spaces.project_record_config(pre_child)
        except execution_spaces.ExecutionSpaceError as exc:
            return _unapplied(finding, str(exc))
        term_ok, reason = _controller_positively_terminal(pre_ctrl, pre_child, session_state_dir=session_state_dir)
        if not term_ok:
            return _unapplied(finding, reason)
        child_fence, ctrl_fence = _record_fence(pre_child), _record_fence(pre_ctrl)
        with ExitStack() as stack:
            _lock_ordered(stack, yaml_path, ctrl_path)
            rec = tracking.load_record(yaml_path)
            if rec.controller_metadata_opaque:
                return _unapplied(finding, "controller metadata opaque", rec.worktree_id)
            controller = tracking.load_record(ctrl_path)
            if controller.repo != parsed.project or controller.worktree_id != parsed.worktree_id:
                return _unapplied(finding, "controller ledger identity mismatch", rec.worktree_id)
            if _record_fence(rec) != child_fence or _record_fence(controller) != ctrl_fence:
                return _unapplied(finding, "child or controller record changed during observation", rec.worktree_id)
            try:
                execution_spaces.require_record_mutation(rec, receiving_cfg)
            except execution_spaces.ExecutionSpaceError as exc:
                return _unapplied(finding, str(exc))
            if not any(
                r.state == "active"
                and r.controller_ref == finding.target_ref
                and r.controller_session_id == finding.session_id
                for r in (rec.controllers or ())
            ):
                return _unapplied(finding, "controller relation already ended or rebound", rec.worktree_id)
            try:
                ctrl.end_controller_relation(
                    rec,
                    controller_ref=finding.target_ref,
                    controller_session_id=finding.session_id,
                    save=False,
                )
            except tracking.ControllerRelationError as exc:
                return _unapplied(finding, f"controller relation mutation refused: {exc}", rec.worktree_id)
            original = yaml_path.read_bytes()
            audit = _write_backup_and_audit(
                yaml_path, original, action=finding.kind,
                detail=f"end terminal controller relation {finding.target_ref}",
                worktree_id=rec.worktree_id,
            )
            tracking._save_record_unlocked(rec, yaml_path)
            saved_rec = rec
        tracking._flush_session_projections(saved_rec)
        return {"worktree_id": saved_rec.worktree_id, "kind": finding.kind, "applied": True, "target_ref": finding.target_ref, **audit}

    return _unapplied(finding, "unsupported finding")


def _apply_self_session_batch(
    batch: list[CloseoutFinding],
    *,
    yaml_path: Path,
    session_state_dir: Path,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Revalidate and settle all repairable self-session groups on one record in one O(N) pass."""
    pre = tracking.load_record(yaml_path)
    try:
        receiving_cfg = execution_spaces.project_record_config(pre)
    except execution_spaces.ExecutionSpaceError as exc:
        return [_unapplied(f, str(exc)) for f in batch]
    pre_fence = _record_fence(pre)
    pre_groups = {
        sid: (claims, repairable, reason)
        for sid, claims, repairable, reason in _finalized_self_session_groups(
            pre, session_state_dir=session_state_dir, now=now,
        )
    }
    qualified: list[tuple[CloseoutFinding, tuple[str, ...]]] = []
    results: list[dict[str, Any]] = []
    for finding in batch:
        grp = pre_groups.get(finding.session_id or "")
        if grp is None or not grp[1]:
            results.append(_unapplied(finding, grp[2] if grp is not None else "self-session claim group no longer qualifies"))
        else:
            qualified.append((finding, tuple(c.ref for c in grp[0])))
    if not qualified:
        return results
    with tracking._RecordLock(yaml_path, require_sidecar=True):
        rec = tracking.load_record(yaml_path)
        if _record_fence(rec) != pre_fence:
            return results + [_unapplied(f, "record changed during observation", rec.worktree_id) for f, _ in qualified]
        try:
            execution_spaces.require_record_mutation(rec, receiving_cfg)
        except execution_spaces.ExecutionSpaceError as exc:
            return results + [_unapplied(f, str(exc)) for f, _ in qualified]
        to_apply: list[tuple[CloseoutFinding, list[tracking_claims.ResourceClaim]]] = []
        for finding, expected_refs in qualified:
            group_claims = [
                c for c in rec.resources
                if c.kind == "session" and (c.is_live or c.is_unsettled) and c.ref in expected_refs
            ]
            if len(group_claims) != len(expected_refs):
                results.append(_unapplied(finding, "claim group changed during observation", rec.worktree_id))
            elif any(_claim_reserved_or_unverifiable(rec, c) for c in group_claims):
                results.append(_unapplied(finding, "claim group has active or unverifiable handoff reservation", rec.worktree_id))
            else:
                to_apply.append((finding, group_claims))
        if not to_apply:
            return results
        original = yaml_path.read_bytes()
        sids_desc = ", ".join(f.session_id or "" for f, _ in to_apply)
        total_claims = sum(len(gc) for _, gc in to_apply)
        audit = _write_backup_and_audit(
            yaml_path, original, action="finalized-self-session-claims",
            detail=f"release {total_claims} finalized self-session claim(s) for {sids_desc}",
            worktree_id=rec.worktree_id,
        )
        for finding, group_claims in to_apply:
            for claim in group_claims:
                claim.state = obligations.RELEASED
            results.append({
                "worktree_id": rec.worktree_id,
                "kind": finding.kind,
                "applied": True,
                "released_count": len(group_claims),
                **audit,
            })
        tracking.save_record(rec, yaml_path)
    return results


def run_closeout_reconcile(
    *,
    project: str | None = None,
    worktree_id: str | None = None,
    apply: bool = False,
    session_state_dir: Path | None = None,
    records: list[tracking.WorktreeRecord] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    state_dir = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    loaded = records if records is not None else _load_all_local_records(project)
    by_key = {(rec.repo, rec.worktree_id): rec for rec in loaded if rec.status != "archived"}
    findings = audit_closeout(loaded, worktree_id=worktree_id, session_state_dir=state_dir, now=now)

    actions: list[dict[str, Any]] = []
    if apply:
        self_batches: dict[tuple[str, str], list[CloseoutFinding]] = {}
        other_findings: list[CloseoutFinding] = []
        for finding in findings:
            if not finding.repairable:
                continue
            if finding.kind == "finalized-self-session-claims" and finding.session_id:
                self_batches.setdefault((finding.repo, finding.worktree_id), []).append(finding)
            else:
                other_findings.append(finding)
        for key, batch in self_batches.items():
            rec = by_key.get(key)
            if rec is None or not rec.yaml_path:
                actions.extend(_unapplied(f, "tracking record path unavailable") for f in batch)
                continue
            try:
                actions.extend(
                    _apply_self_session_batch(batch, yaml_path=Path(rec.yaml_path), session_state_dir=state_dir, now=now)
                )
            except TimeoutError as exc:
                actions.extend(_unapplied(f, f"record lock timeout: {exc}") for f in batch)
        for finding in other_findings:
            rec = by_key.get((finding.repo, finding.worktree_id))
            if rec is None or not rec.yaml_path:
                actions.append(_unapplied(finding, "tracking record path unavailable"))
                continue
            try:
                actions.append(
                    _apply_finding(finding, yaml_path=Path(rec.yaml_path), session_state_dir=state_dir, now=now)
                )
            except TimeoutError as exc:
                actions.append(_unapplied(finding, f"record lock timeout: {exc}"))

    return {
        "schema": SCHEMA,
        "mode": "fix" if apply else "report",
        "worktree_id": worktree_id,
        "findings": [f.to_dict() for f in findings],
        "repairable_count": sum(1 for f in findings if f.repairable),
        "applied_count": sum(1 for a in actions if a.get("applied")),
        "actions": actions,
    }


def targeted_doctor(args: argparse.Namespace) -> int:
    json_mode = bool(getattr(args, "json", False))
    if not getattr(args, "reconcile_closeout", False):
        msg = "--closeout-worktree requires --reconcile-closeout"
        if json_mode:
            output._json_output({"schema": SCHEMA, "ok": False, "error": msg})
        else:
            output.err(msg)
        return 1
    for field in _OTHER_PASSES:
        val = getattr(args, field, None)
        if val is not None and val is not False:
            msg = f"--reconcile-closeout cannot be combined with --{field.replace('_', '-')}"
            if json_mode:
                output._json_output({"schema": SCHEMA, "ok": False, "error": msg})
            else:
                output.err(msg)
            return 1
    try:
        proj = cfg.project_name()
    except Exception:
        proj = None
    report = run_closeout_reconcile(
        project=proj,
        worktree_id=getattr(args, "closeout_worktree", None),
        apply=bool(getattr(args, "fix", False)),
    )
    if json_mode:
        output._json_output(report)
    else:
        print(f"Closeout reconciliation doctor ({report['mode']})")
        findings = report["findings"]
        if not findings:
            print("  \u2713 No closeout reconciliation findings.")
        else:
            print(
                f"  ! Findings: {len(findings)} total, {report['repairable_count']} repairable"
                + (f", {report['applied_count']} applied" if report["mode"] == "fix" else "")
            )
            for item in findings:
                tag = "repairable" if item["repairable"] else "report-only"
                print(f"    - [{item['kind']}] {item['repo']}/{item['worktree_id']} ({tag}): {item['detail']}")
    return 0
