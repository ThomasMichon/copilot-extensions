"""Targeted ``agent-worktrees doctor --stitch-ownership`` driver and safe fixer.

Report-only by default; ``--fix`` applies only corroborated, unambiguous
ownership repairs under per-record locks while retaining exact-bytes backups
and structured JSON audit entries. Duplicate occupied head sessions are
reconciled exclusively through
:func:`session_cwd_guard.reconcile_foreign_session_registration`.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from . import config as cfg
from . import (
    execution_spaces,
    installer as inst,
    obligations,
    output,
    ownership_stitcher as stitcher,
    ownership_transcript_sweep as sweep,
    session_cwd_guard,
    sessions,
    tracking,
    tracking_controller_relations as ctrl,
    tracking_lookup,
)

SCHEMA = "agent-worktrees.ownership-stitch.v1"
_OTHER_PASSES = (
    "agenda", "agenda_source_home", "agenda_export_home", "agenda_lane",
    "agenda_store_id", "agenda_operation_id", "agenda_expected_revision",
    "reconcile_closeout", "closeout_worktree",
    "repair_orphaned_owner", "repair_foreign_session", "session_id", "new_head",
    "recovery_report", "repair_machine_record", "from_machine", "to_machine",
    "guest_distribution", "repair_creation", "seed_id", "repair_record",
    "bound_agent_end_field", "gc_sessions", "prune_pivots", "apply_daemon_health",
)


def add_doctor_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--stitch-ownership",
        action="store_true",
        dest="stitch_ownership",
        help="Audit session-bound vs bare worktree ownership across tracking "
        "records and Copilot session-state/events*.jsonl (report-only by "
        "default; combine with --fix to apply corroborated repairs).",
    )
    parser.add_argument(
        "--worktree-id",
        metavar="WORKTREE_ID",
        default=None,
        help="With --stitch-ownership: inspect or repair one exact worktree ID.",
    )
    parser.add_argument(
        "--stitch-max-sessions",
        type=int,
        default=None,
        help=f"Maximum session-state directories to sweep (default: {stitcher.DEFAULT_MAX_SESSIONS}).",
    )
    parser.add_argument(
        "--stitch-max-bytes-mb",
        type=int,
        default=None,
        help="Maximum total MiB of events*.jsonl bytes to scan (default: 256).",
    )


def _load_all_local_records(project_hint: str | None) -> list[tracking.WorktreeRecord]:
    seen: set[str] = set()
    records: list[tracking.WorktreeRecord] = []
    project_names: list[str] = []
    if project_hint:
        project_names.append(project_hint)
    try:
        reg = inst.read_projects_registry()
        for name in sorted((reg.get("projects") or {}).keys()):
            if isinstance(name, str) and cfg._PROJECT_NAME_RE.fullmatch(name) and name not in project_names:
                project_names.append(name)
    except Exception:
        pass
    for proj in project_names:
        try:
            tdir = cfg.project_dir(proj) / "worktrees"
        except Exception:
            continue
        if not tdir.is_dir():
            continue
        key = str(tdir.resolve())
        if key in seen:
            continue
        seen.add(key)
        try:
            records.extend(tracking.list_records(tdir))
        except Exception:
            continue
    return records


def _write_backup_and_audit(
    yaml_path: Path,
    original_bytes: bytes,
    *,
    action: str,
    detail: str,
    worktree_id: str,
) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256(original_bytes).hexdigest()[:12]
    audit_dir = yaml_path.parent / worktree_id / "ownership-stitch-audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    backup_path = audit_dir / f"{stamp}-{digest}.yaml.bak"
    tracking._atomic_write(backup_path, original_bytes)
    entry = {
        "schema": SCHEMA,
        "at": now.isoformat(),
        "worktree_id": worktree_id,
        "action": action,
        "detail": detail,
        "backup": str(backup_path),
        "original_sha256": hashlib.sha256(original_bytes).hexdigest(),
    }
    audit_log = audit_dir / "audit.jsonl"
    fd = os.open(audit_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return {"backup": str(backup_path), "audit_log": str(audit_log)}


def _apply_owner_stitch(
    finding: stitcher.OwnershipFinding,
    *,
    yaml_path: Path,
    audited_rec: tracking.WorktreeRecord,
    session_state_dir: Path | None = None,
    all_records: list[tracking.WorktreeRecord] | None = None,
    ownership_snapshot: session_cwd_guard.OwnershipSnapshot | None = None,
) -> dict[str, Any]:
    target_owner_ref = finding.target_owner_ref
    if not target_owner_ref:
        return {"applied": False, "reason": "missing target_owner_ref"}
    parsed_owner = tracking.parse_claim_ref(target_owner_ref)
    if parsed_owner is None or not parsed_owner.is_qualified or not parsed_owner.project:
        return {"applied": False, "reason": "target_owner_ref is not qualified"}

    owner_yaml = cfg.project_dir(parsed_owner.project) / "worktrees" / f"{parsed_owner.worktree_id}.yaml"
    if not owner_yaml.is_file() or sweep.is_reparse_or_symlink(owner_yaml):
        return {"applied": False, "reason": f"owner record {parsed_owner.project}/{parsed_owner.worktree_id} is absent"}

    # Perform shared project-wide discovery and peer-record loads OUTSIDE record locks
    # so record locks stay minimal and never block unrelated writers.
    is_session_derived = finding.kind in ("parent-session-missing-owner", "transcript-corroborated-owner")
    peer_records: list[tracking.WorktreeRecord] = []
    recheck_ownership: session_cwd_guard.OwnershipSnapshot | None = None
    if is_session_derived:
        if not finding.target_session_id:
            return {"applied": False, "reason": "missing target_session_id for session-derived repair"}
        recheck_ownership = (
            ownership_snapshot
            if ownership_snapshot is not None
            else session_cwd_guard.build_ownership_snapshot(parsed_owner.project or None)
        )
        for item in (all_records or []):
            if (item.repo, item.worktree_id) in (
                (parsed_owner.project, parsed_owner.worktree_id),
                (audited_rec.repo, audited_rec.worktree_id),
            ):
                continue
            if item.yaml_path and Path(item.yaml_path).is_file():
                try:
                    peer_records.append(tracking.load_record(Path(item.yaml_path)))
                except Exception:
                    peer_records.append(item)
            else:
                peer_records.append(item)

    ordered_locks = sorted(
        {yaml_path.resolve(), owner_yaml.resolve()},
        key=lambda p: os.path.normcase(str(p)),
    )
    with ExitStack() as stack:
        for lock_path in ordered_locks:
            stack.enter_context(tracking._RecordLock(lock_path, require_sidecar=True))
        record = tracking.load_record(yaml_path)
        try:
            execution_spaces.require_project_record_mutation(record)
        except execution_spaces.ExecutionSpaceError as exc:
            return {"applied": False, "reason": str(exc)}
        if record.status == "archived":
            return {"applied": False, "reason": "target worktree is archived"}
        if stitcher.classify_worktree_ownership(record) != "bare":
            return {"applied": False, "reason": "target worktree is no longer bare"}
        if record.owner_ref:
            return {"applied": False, "reason": f"worktree already has owner_ref '{record.owner_ref}'"}
        if record.controller_metadata_opaque:
            return {"applied": False, "reason": "controller metadata is opaque"}
        if (
            record.creation_nonce != audited_rec.creation_nonce
            or record.parent_session != audited_rec.parent_session
            or (record.pair_id, record.pair_role, record.pair_ref, record.pair_kind)
            != (audited_rec.pair_id, audited_rec.pair_role, audited_rec.pair_ref, audited_rec.pair_kind)
        ):
            return {"applied": False, "reason": "target worktree identity or relationship fields changed since audit"}

        owner_rec = tracking.load_record(owner_yaml)
        try:
            execution_spaces.require_project_record_mutation(owner_rec)
        except execution_spaces.ExecutionSpaceError as exc:
            return {"applied": False, "reason": f"owner record not mutable: {exc}"}
        if owner_rec.status == "archived":
            return {"applied": False, "reason": f"owner record {owner_rec.worktree_id} is archived"}
        if stitcher.classify_worktree_ownership(owner_rec) != "session-bound":
            return {"applied": False, "reason": f"owner record {owner_rec.worktree_id} is not session-bound"}
        if (
            finding.target_owner_creation_nonce is None
            or owner_rec.creation_nonce != finding.target_owner_creation_nonce
        ):
            return {
                "applied": False,
                "reason": f"owner record {owner_rec.worktree_id} incarnation (creation_nonce) changed since audit",
            }
        if finding.kind == "paired-missing-owner":
            from . import record_reporting

            if (
                record.pair_role != "knowledge"
                or owner_rec.pair_role != "harness"
                or not tracking_lookup.reciprocal_pair_subjects(record, owner_rec)
            ):
                return {"applied": False, "reason": "reciprocal pair relationship no longer holds"}
            if not record_reporting.same_reporter(record, owner_rec):
                return {"applied": False, "reason": "reciprocal harness belongs to a different execution space"}

        if is_session_derived and finding.target_session_id:
            assert recheck_ownership is not None
            recheck_records = [*peer_records, owner_rec, record]
            by_key, by_id, by_session = stitcher._index_local_records(recheck_records)
            recheck_errors: list[str] = []
            outcome, resolved_owner, desc, _cites = stitcher._resolve_session_owning_worktree(
                finding.target_session_id,
                by_key=by_key,
                by_id=by_id,
                by_session=by_session,
                ownership=recheck_ownership,
                session_state_dir=session_state_dir,
                meta_cache=None,
                read_errors=recheck_errors,
            )
            if (
                recheck_errors
                or outcome != "worktree"
                or resolved_owner is None
                or (resolved_owner.repo, resolved_owner.worktree_id) != (owner_rec.repo, owner_rec.worktree_id)
            ):
                return {
                    "applied": False,
                    "reason": f"session {finding.target_session_id} no longer resolves uniquely to {owner_rec.repo}/{owner_rec.worktree_id} ({desc})",
                }

        conflict = stitcher._conflicting_controller_relation(
            record,
            target_owner_ref=target_owner_ref,
            target_session_id=finding.target_session_id,
        )
        if conflict is not None:
            return {"applied": False, "reason": conflict}

        # Prepare and validate BOTH child and reciprocal owner mutations in-memory
        # BEFORE writing any backups or saving either record.
        record.owner_ref = target_owner_ref
        if finding.target_session_id and not record.parent_session:
            record.parent_session = finding.target_session_id
        owner_sessions = {
            entry.session_id for entry in (owner_rec.sessions or ()) if entry.session_id
        }
        try:
            for relation in list(record.controllers or ()):
                if (
                    relation.state == "active"
                    and relation.source == "parent-session"
                    and relation.controller_ref is None
                    and (
                        (
                            finding.target_session_id is not None
                            and relation.controller_session_id == finding.target_session_id
                        )
                        or (
                            finding.target_session_id is None
                            and relation.controller_session_id in owner_sessions
                        )
                    )
                ):
                    ctrl.end_controller_relation(
                        record,
                        controller_session_id=relation.controller_session_id,
                        save=False,
                    )
            ctrl.set_controller_relation(
                record,
                controller_ref=target_owner_ref,
                controller_session_id=parsed_owner.session,
                source="owner-ref",
                save=False,
            )
        except tracking.ControllerRelationError as exc:
            return {"applied": False, "reason": f"child controller mutation refused: {exc}"}

        # Validate reciprocal outbound worktree claim on the owner in-memory before any disk write.
        # Unfinished children require an unsettled (active/held) obligation; settled/released/at-rest
        # claims only satisfy an already-finalized child.
        child_machine = parsed_owner.machine or record.execution_machine or record.machine or ""
        child_ref = tracking.format_claim_ref(child_machine, record.repo, record.worktree_id)
        child_is_finalized = record.status == "finalized"
        has_reciprocal = any(
            c.kind == "worktree"
            and not c.metadata_opaque
            and not c.has_producer
            and (child_is_finalized or c.state in ("", obligations.ACTIVE))
            and (p := tracking.parse_claim_ref(c.ref)) is not None
            and p.is_qualified
            and not p.session
            and p.machine == child_machine
            and p.project == record.repo
            and p.worktree_id == record.worktree_id
            for c in (owner_rec.resources or ())
        )
        need_owner_save = False
        if not has_reciprocal and child_machine:
            claim_state = (
                obligations.RELEASED if record.status == "finalized" else obligations.ACTIVE
            )
            try:
                tracking.add_resource_claim(
                    owner_rec,
                    tracking.ResourceClaim(
                        kind="worktree",
                        ref=child_ref,
                        created_at=tracking._now_iso(),
                        state=claim_state,
                        note="Restored reciprocal ownership claim via doctor --stitch-ownership",
                    ),
                    save=False,
                )
            except ValueError as exc:
                return {"applied": False, "reason": f"owner reciprocal claim refused: {exc}"}
            need_owner_save = True

        original_bytes = yaml_path.read_bytes()
        audit = _write_backup_and_audit(
            yaml_path,
            original_bytes,
            action=finding.kind,
            detail=f"stitch owner_ref={target_owner_ref}",
            worktree_id=record.worktree_id,
        )
        if need_owner_save:
            owner_bytes = owner_yaml.read_bytes()
            _write_backup_and_audit(
                owner_yaml,
                owner_bytes,
                action="restore-reciprocal-owner-claim",
                detail=f"restore reciprocal worktree claim {child_ref} for stitched child {record.repo}/{record.worktree_id}",
                worktree_id=owner_rec.worktree_id,
            )
            tracking.save_record(owner_rec, owner_yaml)

        tracking.save_record(record, yaml_path)
        return {
            "applied": True,
            "worktree_id": record.worktree_id,
            "kind": finding.kind,
            "owner_ref": target_owner_ref,
            **audit,
        }


def _apply_end_self_controller(
    finding: stitcher.OwnershipFinding,
    *,
    yaml_path: Path,
) -> dict[str, Any]:
    sid = finding.target_session_id
    if not sid:
        return {"applied": False, "reason": "missing target_session_id"}
    with tracking._RecordLock(yaml_path, require_sidecar=True):
        record = tracking.load_record(yaml_path)
        try:
            execution_spaces.require_project_record_mutation(record)
        except execution_spaces.ExecutionSpaceError as exc:
            return {"applied": False, "reason": str(exc)}
        if record.controller_metadata_opaque:
            return {"applied": False, "reason": "controller metadata is opaque"}
        if sid not in stitcher._self_referential_controller_sessions(record):
            return {"applied": False, "reason": "self-referential parent-session controller is no longer active"}
        original_bytes = yaml_path.read_bytes()
        audit = _write_backup_and_audit(
            yaml_path,
            original_bytes,
            action=finding.kind,
            detail=f"end self-referential parent-session controller {sid}",
            worktree_id=record.worktree_id,
        )
        ctrl.end_controller_relation(
            record,
            controller_session_id=sid,
            save=False,
        )
        tracking.save_record(record, yaml_path)
        return {
            "applied": True,
            "worktree_id": record.worktree_id,
            "kind": finding.kind,
            "ended_session_id": sid,
            **audit,
        }


def run_stitch_ownership(
    *,
    project: str | None = None,
    worktree_id: str | None = None,
    apply: bool = False,
    session_state_dir: Path | None = None,
    records: list[tracking.WorktreeRecord] | None = None,
    max_sessions: int = stitcher.DEFAULT_MAX_SESSIONS,
    max_total_bytes: int = stitcher.DEFAULT_MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    """Run ownership audit and optional lock-held ``--fix`` repairs."""
    state_dir = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    loaded = records if records is not None else _load_all_local_records(project)
    by_key = {(rec.repo, rec.worktree_id): rec for rec in loaded if rec.status != "archived"}

    findings, summary, sweep_stats = stitcher.audit_ownership(
        loaded,
        worktree_id=worktree_id,
        session_state_dir=state_dir,
        max_sessions=max_sessions,
        max_total_bytes=max_total_bytes,
    )

    actions: list[dict[str, Any]] = []
    if apply:
        first_proj = next((rec.repo for rec in loaded if rec.repo), None)
        shared_snapshot = session_cwd_guard.build_ownership_snapshot(first_proj)
        for finding in findings:
            if not finding.repairable:
                continue
            rec = by_key.get((finding.repo, finding.worktree_id))
            if rec is None or not rec.yaml_path:
                actions.append({
                    "worktree_id": finding.worktree_id,
                    "kind": finding.kind,
                    "applied": False,
                    "reason": "tracking record path unavailable",
                })
                continue
            yaml_path = Path(rec.yaml_path)
            if finding.kind in (
                "paired-missing-owner",
                "parent-session-missing-owner",
                "transcript-corroborated-owner",
            ):
                actions.append(
                    _apply_owner_stitch(
                        finding,
                        yaml_path=yaml_path,
                        audited_rec=rec,
                        session_state_dir=state_dir,
                        all_records=loaded,
                        ownership_snapshot=shared_snapshot,
                    )
                )
            elif finding.kind == "self-referential-parent-session":
                actions.append(_apply_end_self_controller(finding, yaml_path=yaml_path))
            elif finding.kind == "duplicate-occupied-head" and finding.target_session_id:
                try:
                    audit_dir = yaml_path.parent / finding.worktree_id / "ownership-stitch-audit"
                    res = session_cwd_guard.reconcile_foreign_session_registration(
                        yaml_path,
                        finding.target_session_id,
                        session_state_dir=state_dir,
                        audit_backup_dir=audit_dir,
                    )
                    reconciled = bool(res.get("reconciled"))
                    actions.append({
                        "worktree_id": finding.worktree_id,
                        "kind": finding.kind,
                        "applied": reconciled,
                        "session_id": finding.target_session_id,
                        "winning_worktree_id": finding.winning_worktree_id,
                        "result": res,
                        **({"backup": res["backup"], "audit_log": res["audit_log"]} if "backup" in res else {}),
                    })
                except ValueError as exc:
                    actions.append({
                        "worktree_id": finding.worktree_id,
                        "kind": finding.kind,
                        "applied": False,
                        "session_id": finding.target_session_id,
                        "reason": str(exc),
                    })

    return {
        "schema": SCHEMA,
        "mode": "fix" if apply else "report",
        "worktree_id": worktree_id,
        "summary": summary,
        "sweep": sweep_stats.to_dict(),
        "findings": [item.to_dict() for item in findings],
        "repairable_count": sum(1 for item in findings if item.repairable),
        "applied_count": sum(1 for item in actions if item.get("applied")),
        "actions": actions,
    }


def _render_report(report: dict[str, Any]) -> None:
    mode = report["mode"]
    summary = report["summary"]
    sweep = report["sweep"]
    findings = report["findings"]
    print(f"Ownership-stitching doctor ({mode})")
    print(
        f"  Worktrees: {summary['session_bound']} session-bound, "
        f"{summary['bare_total']} bare ({summary['bare_missing_owner']} missing owner_ref), "
        f"{summary['self_referential_controllers']} self-referential controller(s), "
        f"{summary['duplicate_heads']} duplicate head(s)"
    )
    print(
        f"  Transcript sweep: {sweep['sessions_scanned']} session(s), "
        f"{sweep['files_scanned']} file(s), {sweep['bytes_scanned']} byte(s), "
        f"complete={sweep['complete']}"
    )
    if not findings:
        print("  \u2713 No ownership stitching findings.")
        return
    print(
        f"  ! Findings: {len(findings)} total, {report['repairable_count']} repairable"
        + (f", {report['applied_count']} applied" if mode == "fix" else "")
    )
    for item in findings:
        tag = "repairable" if item["repairable"] else "report-only"
        print(
            f"    - [{item['kind']}] {item['repo']}/{item['worktree_id']} "
            f"({item['ownership_class']}, {tag}): {item['detail']}"
        )
        for cite in item.get("evidence", [])[:3]:
            loc = f"{cite['file']}:{cite['line']}" if cite.get("line") else cite["file"]
            sid = f"session={cite['session_id']} " if cite.get("session_id") else ""
            print(f"        evidence: {sid}{loc} [{cite['match_kind']}] {cite['detail']}")
    for action in report.get("actions", []):
        mark = "\u2713" if action.get("applied") else "!"
        reason = f" ({action['reason']})" if action.get("reason") else ""
        print(f"    {mark} action [{action.get('kind')}] {action.get('worktree_id')}{reason}")


def targeted_doctor(args: argparse.Namespace) -> int:
    json_mode = bool(getattr(args, "json", False))
    if not getattr(args, "stitch_ownership", False):
        msg = "--worktree-id and --stitch-max-* require --stitch-ownership"
        if json_mode:
            output._json_output({"schema": SCHEMA, "ok": False, "error": msg})
        else:
            output.err(msg)
        return 1
    for field in _OTHER_PASSES:
        if getattr(args, field, None) is not None and getattr(args, field, None) is not False:
            msg = f"--stitch-ownership cannot be combined with --{field.replace('_', '-')}"
            if json_mode:
                output._json_output({"schema": SCHEMA, "ok": False, "error": msg})
            else:
                output.err(msg)
            return 1

    try:
        proj = cfg.project_name()
    except Exception:
        proj = None

    raw_max_sessions = getattr(args, "stitch_max_sessions", None)
    raw_max_bytes_mb = getattr(args, "stitch_max_bytes_mb", None)
    max_sessions = max(1, int(raw_max_sessions if raw_max_sessions is not None else stitcher.DEFAULT_MAX_SESSIONS))
    max_bytes_mb = max(1, int(raw_max_bytes_mb if raw_max_bytes_mb is not None else (stitcher.DEFAULT_MAX_TOTAL_BYTES // (1024 * 1024))))
    report = run_stitch_ownership(
        project=proj,
        worktree_id=getattr(args, "worktree_id", None),
        apply=bool(getattr(args, "fix", False)),
        max_sessions=max_sessions,
        max_total_bytes=max_bytes_mb * 1024 * 1024,
    )
    if json_mode:
        output._json_output(report)
    else:
        _render_report(report)
    return 0
