"""Foreign-CWD session registration guards and exact ledger-backed reconciliation."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

import yaml

from . import config as cfg
from . import installer as inst
from . import session_self_claims, sessions, tracking, tracking_lifecycle

SelectorKind = Literal["explicit", "env-binding", "mux", "cwd"]
ProjectScopes = list[tuple[str | None, Path, list[tuple[str, str]]]]


def _normalize_path(raw: str) -> str:
    """Normalize a path for separator-bounded containment checks."""
    return os.path.normcase(os.path.realpath(os.path.expanduser(raw)))


def cwd_within(cwd: str | None, root: str | None) -> bool:
    """Return True iff *cwd* is equal to or strictly inside *root*."""
    if not cwd or not root:
        return False
    try:
        candidate = _normalize_path(cwd)
        expected = _normalize_path(root)
        return os.path.commonpath([candidate, expected]) == expected
    except (OSError, ValueError):
        return False


def _read_workspace_cwd(session_id: str, *, session_state_dir: Path | None = None) -> str | None:
    """Read the recorded native workspace CWD from ``workspace.yaml`` if present."""
    if not session_id or "/" in session_id or "\\" in session_id or session_id in (".", ".."):
        return None
    root = session_state_dir if session_state_dir is not None else sessions._session_state_dir()
    workspace_path = root / session_id / "workspace.yaml"
    if not workspace_path.is_file():
        return None
    try:
        data = yaml.safe_load(workspace_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("cwd")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _iter_project_scopes(active_project: str | None) -> list[tuple[str | None, Path, list[tuple[str, str]]]]:
    """Collect ``(project, tracking_dir, [(repo_name, anchor), ...])`` without mutating active project."""
    scopes: list[tuple[str | None, Path, list[tuple[str, str]]]] = []
    seen_dirs: set[str] = set()

    def _anchors_for_config(config_obj: cfg.Config | None) -> list[tuple[str, str]]:
        if config_obj is None:
            return []
        anchors: list[tuple[str, str]] = []
        for repo_name, repo_cfg in (config_obj.repos or {}).items():
            anchor = getattr(repo_cfg, "anchor", "")
            if isinstance(anchor, str) and anchor.strip():
                anchors.append((repo_name, anchor.strip()))
        return anchors

    try:
        active_dir = cfg.tracking_dir()
        active_key = _normalize_path(str(active_dir))
        seen_dirs.add(active_key)
        active_cfg: cfg.Config | None = None
        try:
            active_cfg = cfg.load_config(project=active_project)
        except Exception:
            active_cfg = None
        scopes.append((active_project, active_dir, _anchors_for_config(active_cfg)))
    except Exception:
        pass

    try:
        registry = inst.read_projects_registry()
        projects = registry.get("projects") if isinstance(registry, dict) else None
    except Exception:
        projects = None
    if isinstance(projects, dict):
        for project_name in projects:
            if not isinstance(project_name, str) or not project_name:
                continue
            try:
                tdir = cfg.project_dir(project_name) / "worktrees"
                key = _normalize_path(str(tdir))
            except Exception:
                continue
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            proj_cfg: cfg.Config | None = None
            try:
                proj_cfg = cfg.load_project_config(project_name)
            except Exception:
                proj_cfg = None
            scopes.append((project_name, tdir, _anchors_for_config(proj_cfg)))
    return scopes


def cwd_matches_foreign_checkout(
    cwd: str | None,
    *,
    target_project: str | None,
    target_worktree_id: str,
    target_worktree_path: str | None,
    scopes: ProjectScopes | None = None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if *cwd* belongs to a different worktree or a repo anchor."""
    if not cwd or not target_worktree_path:
        return False, ""
    if cwd_within(cwd, target_worktree_path):
        return False, ""

    resolved_scopes = scopes if scopes is not None else _iter_project_scopes(target_project)
    best_match: tuple[int, str, str] | None = None
    for project_name, tdir, _anchors in resolved_scopes:
        if not tdir.is_dir():
            continue
        try:
            records = tracking.list_records(tdir, copy_records=False)
        except Exception:
            continue
        for rec in records:
            if not rec.worktree_path:
                continue
            if not cwd_within(cwd, rec.worktree_path):
                continue
            if rec.worktree_id == target_worktree_id and (
                project_name == target_project or rec.repo == target_project
            ):
                return False, ""
            norm_len = len(_normalize_path(rec.worktree_path))
            if best_match is None or norm_len > best_match[0]:
                best_match = (norm_len, rec.worktree_id, rec.worktree_path)
    if best_match is not None:
        return True, f"cwd belongs to tracked worktree '{best_match[1]}'"

    for _project_name, _tdir, anchors in resolved_scopes:
        for repo_name, anchor in anchors:
            if cwd_within(cwd, anchor):
                return True, f"cwd belongs to repository anchor for '{repo_name}'"
    return False, ""


def _load_target_record(worktree_id: str) -> tracking.WorktreeRecord | None:
    try:
        yaml_path = tracking._owning_tracking_dir(worktree_id) / f"{worktree_id}.yaml"
        if not yaml_path.exists():
            return None
        return tracking.load_record(yaml_path)
    except Exception:
        return None


def check_registration_admission(
    *,
    session_id: str,
    worktree_id: str,
    cwd: str | None,
    selector_kind: SelectorKind,
    session_state_dir: Path | None = None,
) -> str | None:
    """Return a refusal message when session attribution violates workspace CWD bounds."""
    record = _load_target_record(worktree_id)
    if record is None or not record.worktree_path:
        return None
    target_project = cfg.active_project() or record.repo or None

    if cwd and not cwd_within(cwd, record.worktree_path):
        if selector_kind == "explicit":
            return (
                f"refusing foreign-cwd explicit attribution for worktree '{worktree_id}': "
                f"cwd '{cwd}' is outside '{record.worktree_path}'"
            )
        if selector_kind in ("env-binding", "mux"):
            is_foreign, detail = cwd_matches_foreign_checkout(
                cwd,
                target_project=target_project,
                target_worktree_id=worktree_id,
                target_worktree_path=record.worktree_path,
            )
            if is_foreign:
                return (
                    f"refusing foreign-cwd {selector_kind} attribution for worktree "
                    f"'{worktree_id}': {detail}"
                )

    recorded_cwd = _read_workspace_cwd(session_id, session_state_dir=session_state_dir)
    if recorded_cwd and not cwd_within(recorded_cwd, record.worktree_path):
        is_foreign, detail = cwd_matches_foreign_checkout(
            recorded_cwd,
            target_project=target_project,
            target_worktree_id=worktree_id,
            target_worktree_path=record.worktree_path,
        )
        if is_foreign:
            return (
                f"refusing foreign workspace attribution for session '{session_id}' on "
                f"worktree '{worktree_id}': recorded workspace {detail}"
            )
    return None


def audit_foreign_session_registrations(
    records: Iterable[tracking.WorktreeRecord],
    *,
    session_state_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Audit registered sessions whose native ``workspace.yaml`` CWD belongs elsewhere.

    Preserves legitimate sessionless controller lineage (``parent_session`` with
    ``sessions == []``) by inspecting only tracked ``record.sessions`` entries.
    """
    findings: list[dict[str, Any]] = []
    for record in records:
        if not record.sessions or not record.worktree_path:
            continue
        resolved_head = record.resolved_head_session
        target_project = record.repo or cfg.active_project() or None
        for entry in record.sessions:
            if entry.state in tracking._CONCLUDED_SESSION_STATES:
                continue
            recorded_cwd = _read_workspace_cwd(
                entry.session_id, session_state_dir=session_state_dir,
            )
            if not recorded_cwd or cwd_within(recorded_cwd, record.worktree_path):
                continue
            is_foreign, detail = cwd_matches_foreign_checkout(
                recorded_cwd,
                target_project=target_project,
                target_worktree_id=record.worktree_id,
                target_worktree_path=record.worktree_path,
            )
            if not is_foreign:
                continue
            findings.append({
                "worktree_id": record.worktree_id,
                "worktree_path": record.worktree_path,
                "session_id": entry.session_id,
                "session_state": entry.state,
                "is_head": resolved_head == entry.session_id,
                "recorded_cwd": recorded_cwd,
                "reason": detail,
            })
    return findings


def reconcile_foreign_session_registration(
    yaml_path: Path,
    session_id: str,
    *,
    new_head: str | None = None,
    session_state_dir: Path | None = None,
) -> dict[str, Any]:
    """Reconcile one proven foreign-CWD registration via the authoritative head ledger.

    Does not delete any conversation directory or transcript, classifies
    workspace ownership outside the target record lock, acquires an exclusive
    sidecar-backed ``_RecordLock`` for the read-modify-write transaction, and
    writes a durable ``HeadTransition`` rather than mutating only the
    repairable ``head_session`` cache so projection and cache repair cannot
    reassert the foreign session as head.
    """
    # Phase 1: snapshot and perform fleet-wide classification outside the record lock.
    snapshot = tracking.load_record(yaml_path)
    if snapshot.session_entry(session_id) is None:
        raise ValueError(
            f"session '{session_id}' is not registered on worktree '{snapshot.worktree_id}'"
        )
    recorded_cwd = _read_workspace_cwd(
        session_id, session_state_dir=session_state_dir,
    )
    if not recorded_cwd or cwd_within(recorded_cwd, snapshot.worktree_path):
        raise ValueError(
            f"session '{session_id}' does not have a proven foreign workspace cwd "
            f"for worktree '{snapshot.worktree_id}'"
        )
    target_project = snapshot.repo or cfg.active_project() or None
    scopes = _iter_project_scopes(target_project)
    is_foreign, detail = cwd_matches_foreign_checkout(
        recorded_cwd,
        target_project=target_project,
        target_worktree_id=snapshot.worktree_id,
        target_worktree_path=snapshot.worktree_path,
        scopes=scopes,
    )
    if not is_foreign:
        raise ValueError(
            f"session '{session_id}' workspace cwd '{recorded_cwd}' is not proven "
            f"to belong to another worktree or repository anchor"
        )
    if new_head is not None:
        rep_cwd = _read_workspace_cwd(new_head, session_state_dir=session_state_dir)
        if rep_cwd and not cwd_within(rep_cwd, snapshot.worktree_path):
            rep_foreign, rep_detail = cwd_matches_foreign_checkout(
                rep_cwd,
                target_project=target_project,
                target_worktree_id=snapshot.worktree_id,
                target_worktree_path=snapshot.worktree_path,
                scopes=scopes,
            )
            if rep_foreign:
                raise ValueError(
                    f"replacement head '{new_head}' is also foreign ({rep_detail})"
                )

    # Phase 2: exclusive cross-process lock for fresh re-validation and durable write.
    with tracking._RecordLock(yaml_path, require_sidecar=True):
        record = tracking.load_record(yaml_path)
        if record.worktree_path != snapshot.worktree_path or record.repo != snapshot.repo:
            raise RuntimeError(
                f"worktree '{record.worktree_id}' metadata changed during reconciliation; retry"
            )
        entry = record.session_entry(session_id)
        if entry is None:
            raise ValueError(
                f"session '{session_id}' is not registered on worktree '{record.worktree_id}'"
            )
        if new_head is not None:
            replacement = record.session_entry(new_head)
            if replacement is None or new_head == session_id:
                raise ValueError(
                    f"replacement head '{new_head}' must be another tracked session on "
                    f"worktree '{record.worktree_id}'"
                )
            if replacement.state in tracking._HEAD_INELIGIBLE_STATES:
                raise ValueError(
                    f"replacement head '{new_head}' is not head-eligible (state='{replacement.state}')"
                )

        tracking_lifecycle._ensure_head_ledger(record)
        now = tracking._now_iso()
        authoritative_head = (
            record.resolved_head_session or tracking_lifecycle.yielded_head_session(record)
        )
        prior_head = authoritative_head
        entry.state = "concluded"
        if entry.ended_at is None:
            entry.ended_at = now
        for activation in entry.activations:
            if activation.ended_at is None:
                activation.ended_at = now
                activation.end_recorded_at = now
                activation.end_reason = activation.end_reason or "foreign-cwd-reconcile"
        for handoff in record.handoffs:
            if handoff.state == "pending" and (
                handoff.predecessor == session_id or handoff.candidate == session_id
            ):
                handoff.state = "cancelled"
        for claim in session_self_claims.self_claims(record, session_id):
            if claim.is_live:
                tracking.release_resource_claim(record, claim.ref, save=False)

        if authoritative_head == session_id or new_head is not None:
            tracking_lifecycle._append_head_transition(
                record,
                new_head,
                reason="foreign-cwd-reconcile",
                at=now,
                related_session_ids=(session_id,),
            )
        else:
            tracking_lifecycle._next_lifecycle_revision(record, session_id)
            tracking_lifecycle.repair_head_cache(record)
        tracking.save_record(record, yaml_path)
        return {
            "reconciled": True,
            "worktree_id": record.worktree_id,
            "session_id": session_id,
            "prior_head": prior_head,
            "new_head": record.resolved_head_session,
            "recorded_cwd": recorded_cwd,
            "reason": detail,
            "head_revision": record.head_revision,
        }
