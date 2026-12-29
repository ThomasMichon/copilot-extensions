"""Foreign-CWD session registration guards and exact ledger-backed reconciliation."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time
from typing import Any, Literal

import yaml

from . import config as cfg
from . import execution_spaces, installer as inst, locks, output
from . import session_self_claims, sessions, status_monitor_runtime, tracking, tracking_lifecycle, tracking_write

SelectorKind = Literal["explicit", "env-binding", "mux", "cwd"]
OwnerKind = Literal["worktree", "anchor", "none"]

_MAX_RECONCILE_RETRIES = 3
_SNAPSHOT_CACHE_TTL_S = 2.0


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


def _norm_within(candidate: str, expected: str) -> bool:
    try:
        return os.path.commonpath([candidate, expected]) == expected
    except ValueError:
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


def _iter_project_scopes(
    target_project: str | None,
) -> list[tuple[str | None, Path, list[tuple[str, str]]]]:
    """Collect ``(project, tracking_dir, [(repo_name, anchor), ...])`` without mutating active project."""
    scopes: list[tuple[str | None, Path, list[tuple[str, str]]]] = []
    seen_dirs: set[str] = set()
    seen_projects: set[str] = set()

    def _anchors_for_config(config_obj: cfg.Config | None) -> list[tuple[str, str]]:
        if config_obj is None:
            return []
        anchors: list[tuple[str, str]] = []
        for repo_name, repo_cfg in (config_obj.repos or {}).items():
            anchor = getattr(repo_cfg, "anchor", "")
            if isinstance(anchor, str) and anchor.strip():
                anchors.append((repo_name, anchor.strip()))
        return anchors

    def _add_named_project(project_name: str, *, tdir_override: Path | None = None) -> None:
        if project_name in seen_projects:
            return
        try:
            tdir = tdir_override if tdir_override is not None else (cfg.project_dir(project_name) / "worktrees")
            key = _normalize_path(str(tdir))
        except Exception:
            return
        proj_cfg: cfg.Config | None = None
        try:
            proj_cfg = cfg.load_project_config(project_name)
        except Exception:
            try:
                proj_cfg = cfg.load_config(project=project_name)
            except Exception:
                proj_cfg = None
        anchors = _anchors_for_config(proj_cfg)
        if key in seen_dirs:
            # Still preserve distinct project anchors if tracking dirs alias in synthetic fixtures.
            if anchors:
                scopes.append((project_name, tdir, anchors))
            seen_projects.add(project_name)
            return
        seen_dirs.add(key)
        seen_projects.add(project_name)
        scopes.append((project_name, tdir, anchors))

    ambient_project = cfg.active_project()
    try:
        ambient_dir = cfg.tracking_dir()
    except Exception:
        ambient_dir = None

    if ambient_project:
        _add_named_project(ambient_project, tdir_override=ambient_dir)
    elif ambient_dir is not None:
        active_key = _normalize_path(str(ambient_dir))
        seen_dirs.add(active_key)
        active_cfg: cfg.Config | None = None
        try:
            active_cfg = cfg.load_config(project=None)
        except Exception:
            active_cfg = None
        scopes.append((None, ambient_dir, _anchors_for_config(active_cfg)))

    if target_project:
        _add_named_project(target_project)

    try:
        registry = inst.read_projects_registry()
        projects = registry.get("projects") if isinstance(registry, dict) else None
    except Exception:
        projects = None
    if isinstance(projects, dict):
        for project_name in projects:
            if isinstance(project_name, str) and project_name:
                _add_named_project(project_name)
    return scopes


@dataclass(frozen=True)
class OwnershipSnapshot:
    """Normalized deepest-first snapshot of tracked worktrees and repo anchors."""

    worktrees: tuple[tuple[int, str, str | None, str, str], ...]
    anchors: tuple[tuple[int, str, str, str], ...]
    _cache: dict[str, tuple[OwnerKind, str | None, str, str]]

    def owner_of(self, cwd: str) -> tuple[OwnerKind, str | None, str, str]:
        """Return ``(kind, project, name_or_id, raw_path)`` for the deepest checkout owning *cwd*."""
        norm = _normalize_path(cwd)
        cached = self._cache.get(norm)
        if cached is not None:
            return cached
        best_wt: tuple[int, str | None, str, str] | None = None
        for nlen, wnorm, project_name, wt_id, raw_path in self.worktrees:
            if _norm_within(norm, wnorm):
                best_wt = (nlen, project_name, wt_id, raw_path)
                break
        best_anchor: tuple[int, str, str] | None = None
        for nlen, anorm, repo_name, raw_anchor in self.anchors:
            if _norm_within(norm, anorm):
                best_anchor = (nlen, repo_name, raw_anchor)
                break
        result: tuple[OwnerKind, str | None, str, str] = ("none", None, "", "")
        if best_anchor is not None and (best_wt is None or best_anchor[0] > best_wt[0]):
            result = ("anchor", None, best_anchor[1], best_anchor[2])
        elif best_wt is not None:
            result = ("worktree", best_wt[1], best_wt[2], best_wt[3])
        self._cache[norm] = result
        return result


_snapshot_lock = threading.Lock()
_cached_snapshot: tuple[str | None, str, float, OwnershipSnapshot] | None = None


def invalidate_ownership_snapshot_cache() -> None:
    """Drop the bounded in-process ownership snapshot cache."""
    global _cached_snapshot
    with _snapshot_lock:
        _cached_snapshot = None


def build_ownership_snapshot(
    active_project: str | None,
    *,
    use_cache: bool = False,
) -> OwnershipSnapshot:
    """Build (or reuse within bounded TTL) a deepest-first ownership snapshot."""
    global _cached_snapshot
    active_dir_key = ""
    try:
        tdir = cfg.tracking_dir()
        mtime = tdir.stat().st_mtime_ns if tdir.exists() else 0
        active_dir_key = f"{_normalize_path(str(tdir))}:{mtime}"
    except Exception:
        active_dir_key = ""
    if active_project and active_project != cfg.active_project():
        try:
            target_tdir = cfg.project_dir(active_project) / "worktrees"
            tmtime = target_tdir.stat().st_mtime_ns if target_tdir.exists() else 0
            active_dir_key = f"{active_dir_key}|tgt:{_normalize_path(str(target_tdir))}:{tmtime}"
        except Exception:
            pass
    try:
        reg_path = cfg.install_dir() / "projects.yaml"
        reg_mtime = reg_path.stat().st_mtime_ns if reg_path.exists() else 0
        active_dir_key = f"{active_dir_key}|reg:{reg_mtime}"
    except Exception:
        pass
    now = time.monotonic()
    if use_cache:
        with _snapshot_lock:
            if (
                _cached_snapshot is not None
                and _cached_snapshot[0] == active_project
                and _cached_snapshot[1] == active_dir_key
                and (now - _cached_snapshot[2]) < _SNAPSHOT_CACHE_TTL_S
            ):
                return _cached_snapshot[3]

    worktrees: list[tuple[int, str, str | None, str, str]] = []
    anchors: list[tuple[int, str, str, str]] = []
    seen_anchors: set[str] = set()
    for project_name, tdir, proj_anchors in _iter_project_scopes(active_project):
        for repo_name, anchor in proj_anchors:
            anorm = _normalize_path(anchor)
            if anorm not in seen_anchors:
                seen_anchors.add(anorm)
                anchors.append((len(anorm), anorm, repo_name, anchor))
        if not tdir.is_dir():
            continue
        try:
            records = tracking.list_records(tdir, copy_records=False)
        except Exception:
            continue
        for rec in records:
            if not rec.worktree_path:
                continue
            wnorm = _normalize_path(rec.worktree_path)
            rec_project = rec.repo or project_name
            worktrees.append((len(wnorm), wnorm, rec_project, rec.worktree_id, rec.worktree_path))
    worktrees.sort(key=lambda item: item[0], reverse=True)
    anchors.sort(key=lambda item: item[0], reverse=True)
    snapshot = OwnershipSnapshot(tuple(worktrees), tuple(anchors), {})
    if use_cache:
        with _snapshot_lock:
            _cached_snapshot = (active_project, active_dir_key, now, snapshot)
    return snapshot


def _same_target_owner(
    owner_project: str | None,
    owner_wt_id: str,
    owner_path: str,
    target_project: str | None,
    target_worktree_id: str,
    target_worktree_path: str,
) -> bool:
    if owner_wt_id != target_worktree_id:
        return False
    if target_project and owner_project and owner_project != target_project:
        return False
    return _normalize_path(owner_path) == _normalize_path(target_worktree_path)


def cwd_matches_foreign_checkout(
    cwd: str | None,
    *,
    target_project: str | None,
    target_worktree_id: str,
    target_worktree_path: str | None,
    snapshot: OwnershipSnapshot | None = None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if the deepest checkout owning *cwd* is foreign to target.

    Evaluates deepest tracked-worktree ownership BEFORE accepting outer
    containment so a nested checkout belonging to another worktree or project
    is never accepted as part of an enclosing worktree.
    """
    if not cwd or not target_worktree_path:
        return False, ""
    ownership = snapshot if snapshot is not None else build_ownership_snapshot(target_project)
    kind, owner_project, owner_name, owner_path = ownership.owner_of(cwd)
    if kind == "worktree":
        if _same_target_owner(
            owner_project, owner_name, owner_path,
            target_project, target_worktree_id, target_worktree_path,
        ):
            return False, ""
        return True, f"cwd belongs to tracked worktree '{owner_name}'"
    if kind == "anchor":
        return True, f"cwd belongs to repository anchor for '{owner_name}'"
    if cwd_within(cwd, target_worktree_path):
        return False, ""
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
    snapshot: OwnershipSnapshot | None = None,
) -> str | None:
    """Return a refusal message when session attribution violates workspace CWD bounds."""
    record = _load_target_record(worktree_id)
    if record is None or not record.worktree_path:
        return None
    target_project = record.repo or cfg.active_project() or None
    ownership = snapshot

    def _get_snapshot() -> OwnershipSnapshot:
        nonlocal ownership
        if ownership is None:
            ownership = build_ownership_snapshot(target_project, use_cache=True)
        return ownership

    if cwd:
        if selector_kind == "explicit" and not cwd_within(cwd, record.worktree_path):
            return (
                f"refusing foreign-cwd explicit attribution for worktree '{worktree_id}': "
                f"cwd '{cwd}' is outside '{record.worktree_path}'"
            )
        is_foreign, detail = cwd_matches_foreign_checkout(
            cwd,
            target_project=target_project,
            target_worktree_id=worktree_id,
            target_worktree_path=record.worktree_path,
            snapshot=_get_snapshot(),
        )
        if is_foreign:
            return (
                f"refusing foreign-cwd {selector_kind} attribution for worktree "
                f"'{worktree_id}': {detail}"
            )

    recorded_cwd = _read_workspace_cwd(session_id, session_state_dir=session_state_dir)
    if recorded_cwd:
        is_foreign, detail = cwd_matches_foreign_checkout(
            recorded_cwd,
            target_project=target_project,
            target_worktree_id=worktree_id,
            target_worktree_path=record.worktree_path,
            snapshot=_get_snapshot(),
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
    snapshot: OwnershipSnapshot | None = None,
) -> list[dict[str, Any]]:
    """Audit registered sessions whose native ``workspace.yaml`` CWD belongs elsewhere.

    Reuses a single ownership snapshot across all audited records and preserves
    legitimate sessionless controller lineage (``parent_session`` with
    ``sessions == []``).
    """
    record_list = list(records)
    if not record_list:
        return []
    first_project = next((r.repo for r in record_list if r.repo), None) or cfg.active_project() or None
    ownership = snapshot if snapshot is not None else build_ownership_snapshot(first_project)
    findings: list[dict[str, Any]] = []
    for record in record_list:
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
            if not recorded_cwd:
                continue
            is_foreign, detail = cwd_matches_foreign_checkout(
                recorded_cwd,
                target_project=target_project,
                target_worktree_id=record.worktree_id,
                target_worktree_path=record.worktree_path,
                snapshot=ownership,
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


def apply_session_reconcile_foreign(args: dict[str, Any]) -> dict[str, Any]:
    """Registered ``session_reconcile_foreign`` verb for Single-Writer reconciliation."""
    yaml_path = Path(args["yaml_path"])
    session_id = str(args["session_id"])
    new_head: str | None = args.get("new_head")
    reason = str(args.get("reason") or "foreign workspace cwd")
    raw_state_dir = args.get("session_state_dir")
    state_dir = Path(raw_state_dir) if isinstance(raw_state_dir, str) and raw_state_dir else None

    with tracking._RecordLock(yaml_path, require_sidecar=True):
        record = tracking.load_record(yaml_path)
        try:
            execution_spaces.require_project_record_mutation(record)
        except execution_spaces.ExecutionSpaceError as exc:
            return {"error": "execution_space", "message": str(exc)}

        entry = record.session_entry(session_id)
        if entry is None:
            return {
                "error": "validation",
                "message": f"session '{session_id}' is not registered on worktree '{record.worktree_id}'",
            }
        if entry.state in tracking._CONCLUDED_SESSION_STATES:
            return {
                "error": "validation",
                "message": (
                    f"session '{session_id}' on worktree '{record.worktree_id}' "
                    f"is already '{entry.state}'"
                ),
            }
        current_recorded_cwd = _read_workspace_cwd(session_id, session_state_dir=state_dir)
        current_rep_cwd = (
            _read_workspace_cwd(new_head, session_state_dir=state_dir)
            if new_head is not None else None
        )
        if (
            record.worktree_path != args["expected_worktree_path"]
            or record.repo != args["expected_repo"]
            or record.lifecycle_revision != args["expected_lifecycle_revision"]
            or record.head_revision != args["expected_head_revision"]
            or entry.state != args["expected_entry_state"]
            or len(entry.activations) != args["expected_activations"]
            or current_recorded_cwd != args["expected_recorded_cwd"]
            or (new_head is not None and current_rep_cwd != args.get("expected_rep_cwd"))
        ):
            return {
                "error": "retry",
                "message": f"worktree '{record.worktree_id}' lifecycle or workspace evidence changed before lock acquisition",
            }

        if new_head is not None:
            replacement = record.session_entry(new_head)
            if replacement is None or new_head == session_id:
                return {
                    "error": "validation",
                    "message": (
                        f"replacement head '{new_head}' must be another tracked session on "
                        f"worktree '{record.worktree_id}'"
                    ),
                }
            if replacement.state in tracking._HEAD_INELIGIBLE_STATES:
                return {
                    "error": "validation",
                    "message": (
                        f"replacement head '{new_head}' is not head-eligible "
                        f"(state='{replacement.state}')"
                    ),
                }

        live_claims = [
            claim for claim in session_self_claims.self_claims(record, session_id)
            if claim.is_live
        ]
        for claim in live_claims:
            if tracking.release_resource_claim(record, claim.ref, save=False) is None:
                return {
                    "error": "claim_reserved",
                    "message": (
                        f"cannot release live session claim '{claim.ref}' for '{session_id}' "
                        "(reserved by an active handoff or unverified reservation registry)"
                    ),
                }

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

        raw_restorable = args.get("restorable_predecessors")
        restorable_predecessors: dict[str, str | None] = (
            {str(k): (v if isinstance(v, str) else None) for k, v in raw_restorable.items()}
            if isinstance(raw_restorable, dict)
            else {}
        )
        for pred_id, expected_pred_cwd in restorable_predecessors.items():
            if _read_workspace_cwd(pred_id, session_state_dir=state_dir) != expected_pred_cwd:
                return {
                    "error": "retry",
                    "message": (
                        f"predecessor '{pred_id}' workspace evidence changed "
                        "before lock acquisition"
                    ),
                }

        restored_predecessor: str | None = None
        for handoff in record.handoffs:
            if handoff.state != "pending":
                continue
            if handoff.predecessor != session_id and handoff.candidate != session_id:
                continue
            handoff.state = "cancelled"
            if (
                handoff.candidate == session_id
                and handoff.predecessor != session_id
                and handoff.predecessor in restorable_predecessors
            ):
                predecessor = record.session_entry(handoff.predecessor)
                latest_transition = record.head_transitions[-1] if record.head_transitions else None
                predecessor_is_latest_head = (
                    latest_transition is None
                    or latest_transition.session_id == handoff.predecessor
                )
                if (
                    predecessor is not None
                    and predecessor.state == "yielded"
                    and record.resolved_head_session is None
                    and new_head is None
                    and predecessor_is_latest_head
                ):
                    predecessor.state = "active"
                    tracking_lifecycle._append_head_transition(
                        record,
                        handoff.predecessor,
                        reason="handoff-cancelled",
                        handoff_ordinal=handoff.ordinal,
                        at=now,
                        related_session_ids=(session_id,),
                    )
                    restored_predecessor = handoff.predecessor

        if restored_predecessor is None:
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

        backup_meta: dict[str, str] = {}
        raw_backup_dir = args.get("audit_backup_dir")
        if isinstance(raw_backup_dir, str) and raw_backup_dir.strip():
            from datetime import datetime, timezone
            import hashlib
            import json as _json

            preimage = yaml_path.read_bytes()
            now_utc = datetime.now(timezone.utc)
            bdir = Path(raw_backup_dir)
            bdir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(preimage).hexdigest()
            bpath = bdir / f"{now_utc.strftime('%Y%m%dT%H%M%SZ')}-{digest[:12]}.yaml.bak"
            bpath.write_bytes(preimage)
            alog = bdir / "audit.jsonl"
            with alog.open("a", encoding="utf-8") as handle:
                handle.write(_json.dumps({
                    "schema": "agent-worktrees.ownership-stitch.v1",
                    "at": now_utc.isoformat(),
                    "worktree_id": record.worktree_id,
                    "action": "duplicate-occupied-head",
                    "detail": f"reconcile duplicate occupied head session {session_id}",
                    "backup": str(bpath),
                    "original_sha256": digest,
                }, sort_keys=True) + "\n")
            backup_meta = {"backup": str(bpath), "audit_log": str(alog)}

        tracking.save_record(record, yaml_path)
        return {
            "ok": True,
            "reconciled": True,
            "worktree_id": record.worktree_id,
            "session_id": session_id,
            "prior_head": prior_head,
            "new_head": record.resolved_head_session,
            "restored_predecessor": restored_predecessor,
            "recorded_cwd": current_recorded_cwd,
            "reason": reason,
            "head_revision": record.head_revision,
            **backup_meta,
        }


tracking_write.register_verb(
    "session_reconcile_foreign", apply_session_reconcile_foreign, version=2,
)


def reconcile_foreign_session_registration(
    yaml_path: Path,
    session_id: str,
    *,
    new_head: str | None = None,
    session_state_dir: Path | None = None,
    audit_backup_dir: Path | None = None,
) -> dict[str, Any]:
    """Reconcile one proven foreign-CWD registration via ``tracking_write``.

    Classifies workspace ownership outside the record lock (sharing one
    ownership snapshot across subject and replacement validation), dispatches
    the atomic mutation through the ``session_reconcile_foreign`` verb under
    ``_RecordLock(..., require_sidecar=True)`` with receiving-side mutation
    authority and optimistic lifecycle/workspace revalidation, and retries on
    concurrent drift without scanning the fleet under the lock.
    """
    for _attempt in range(_MAX_RECONCILE_RETRIES):
        snapshot = tracking.load_record(yaml_path)
        entry = snapshot.session_entry(session_id)
        if entry is None:
            raise ValueError(
                f"session '{session_id}' is not registered on worktree '{snapshot.worktree_id}'"
            )
        if entry.state in tracking._CONCLUDED_SESSION_STATES:
            raise ValueError(
                f"session '{session_id}' on worktree '{snapshot.worktree_id}' "
                f"is already '{entry.state}'"
            )
        recorded_cwd = _read_workspace_cwd(
            session_id, session_state_dir=session_state_dir,
        )
        if not recorded_cwd:
            raise ValueError(
                f"session '{session_id}' does not have a proven foreign workspace cwd "
                f"for worktree '{snapshot.worktree_id}'"
            )
        target_project = snapshot.repo or cfg.active_project() or None
        ownership = build_ownership_snapshot(target_project)
        is_foreign, detail = cwd_matches_foreign_checkout(
            recorded_cwd,
            target_project=target_project,
            target_worktree_id=snapshot.worktree_id,
            target_worktree_path=snapshot.worktree_path,
            snapshot=ownership,
        )
        if not is_foreign:
            raise ValueError(
                f"session '{session_id}' does not have a proven foreign workspace cwd "
                f"for worktree '{snapshot.worktree_id}'"
            )

        rep_cwd: str | None = None
        if new_head is not None:
            replacement = snapshot.session_entry(new_head)
            if replacement is None or new_head == session_id:
                raise ValueError(
                    f"replacement head '{new_head}' must be another tracked session on "
                    f"worktree '{snapshot.worktree_id}'"
                )
            if replacement.state in tracking._HEAD_INELIGIBLE_STATES:
                raise ValueError(
                    f"replacement head '{new_head}' is not head-eligible "
                    f"(state='{replacement.state}')"
                )
            rep_cwd = _read_workspace_cwd(new_head, session_state_dir=session_state_dir)
            if rep_cwd:
                rep_foreign, rep_detail = cwd_matches_foreign_checkout(
                    rep_cwd,
                    target_project=target_project,
                    target_worktree_id=snapshot.worktree_id,
                    target_worktree_path=snapshot.worktree_path,
                    snapshot=ownership,
                )
                if rep_foreign:
                    raise ValueError(
                        f"replacement head '{new_head}' is also foreign ({rep_detail})"
                    )

        restorable_predecessors: dict[str, str | None] = {}
        for handoff in snapshot.handoffs:
            if (
                handoff.state != "pending"
                or handoff.candidate != session_id
                or handoff.predecessor == session_id
                or handoff.predecessor in restorable_predecessors
            ):
                continue
            pred_cwd = _read_workspace_cwd(
                handoff.predecessor, session_state_dir=session_state_dir,
            )
            if pred_cwd:
                pred_foreign, _ = cwd_matches_foreign_checkout(
                    pred_cwd,
                    target_project=target_project,
                    target_worktree_id=snapshot.worktree_id,
                    target_worktree_path=snapshot.worktree_path,
                    snapshot=ownership,
                )
                if pred_foreign:
                    continue
            restorable_predecessors[handoff.predecessor] = pred_cwd

        payload: dict[str, Any] = {
            "worktree_id": snapshot.worktree_id,
            "yaml_path": str(yaml_path),
            "session_id": session_id,
            "new_head": new_head,
            "reason": detail,
            "expected_worktree_path": snapshot.worktree_path,
            "expected_repo": snapshot.repo,
            "expected_lifecycle_revision": snapshot.lifecycle_revision,
            "expected_head_revision": snapshot.head_revision,
            "expected_entry_state": entry.state,
            "expected_activations": len(entry.activations),
            "expected_recorded_cwd": recorded_cwd,
            "expected_rep_cwd": rep_cwd,
            "restorable_predecessors": restorable_predecessors,
            "session_state_dir": str(session_state_dir) if session_state_dir is not None else None,
            "audit_backup_dir": str(audit_backup_dir) if audit_backup_dir is not None else None,
        }
        result = tracking_write.dispatch(
            "session_reconcile_foreign",
            payload,
            read_lock_data=lambda: locks.read_lock(status_monitor_runtime._monitor_lock_path()),
            ensure_monitor=None,
            boot_wait_s=0.0,
            min_version=2 if audit_backup_dir is not None else 1,
        )
        if result.get("ok") is True:
            invalidate_ownership_snapshot_cache()
            return result
        err = result.get("error")
        message = str(result.get("message") or "foreign session reconciliation failed")
        if err == "retry":
            continue
        if err == "execution_space":
            raise execution_spaces.ExecutionSpaceError(message)
        if err == "claim_reserved":
            raise RuntimeError(message)
        raise ValueError(message)
    raise RuntimeError(
        f"worktree '{yaml_path.stem}' changed concurrently during foreign session reconciliation; retry"
    )


def add_doctor_arguments(parser: argparse.ArgumentParser) -> None:
    """Register targeted foreign-session audit/reconciliation flags on ``doctor``."""
    parser.add_argument(
        "--repair-foreign-session",
        metavar="WORKTREE_ID",
        help="Audit one tracked worktree for foreign-CWD session registrations; "
        "with --fix --session-id <ID>, reconcile via the authoritative head ledger.",
    )
    parser.add_argument(
        "--session-id",
        metavar="SESSION_ID",
        help="With --repair-foreign-session --fix: exact foreign session ID to reconcile.",
    )
    parser.add_argument(
        "--new-head",
        metavar="SESSION_ID",
        help="Optional head-eligible tracked session to promote when reconciling with --repair-foreign-session --fix.",
    )


def targeted_doctor(args: argparse.Namespace) -> int:
    """Run targeted foreign-session audit or exact reconciliation under ``doctor``."""
    wt_id = str(getattr(args, "repair_foreign_session", "") or "").strip()
    as_json = bool(getattr(args, "json", False))
    fix = bool(getattr(args, "fix", False))
    session_id = getattr(args, "session_id", None)
    new_head = getattr(args, "new_head", None)

    def _fail(message: str, code: int = 1) -> int:
        if as_json:
            output._json_output({"ok": False, "worktree_id": wt_id, "error": message})
        else:
            output.err(message)
        return code

    if not wt_id or "/" in wt_id or "\\" in wt_id or wt_id in (".", ".."):
        return _fail(f"invalid worktree id: {wt_id!r}", code=2)
    try:
        yaml_path = tracking._owning_tracking_dir(wt_id) / f"{wt_id}.yaml"
    except Exception as exc:
        return _fail(f"cannot resolve tracking directory for '{wt_id}': {exc}", code=2)
    if not yaml_path.is_file():
        return _fail(f"tracked worktree '{wt_id}' not found", code=2)

    if fix:
        if not isinstance(session_id, str) or not session_id.strip():
            return _fail("--repair-foreign-session --fix requires --session-id <ID>", code=2)
        try:
            result = reconcile_foreign_session_registration(
                yaml_path,
                session_id.strip(),
                new_head=new_head.strip() if isinstance(new_head, str) and new_head.strip() else None,
            )
        except (ValueError, RuntimeError, execution_spaces.ExecutionSpaceError) as exc:
            return _fail(str(exc), code=1)
        if as_json:
            output._json_output(result)
        else:
            output.ok(
                f"Reconciled foreign session '{result['session_id']}' on '{wt_id}' "
                f"(head: {result['prior_head']} -> {result['new_head']})"
            )
        return 0

    record = tracking.load_record(yaml_path)
    findings = audit_foreign_session_registrations([record])
    if isinstance(session_id, str) and session_id.strip():
        findings = [item for item in findings if item["session_id"] == session_id.strip()]
    report = {
        "ok": True,
        "worktree_id": record.worktree_id,
        "applied": False,
        "count": len(findings),
        "findings": findings,
    }
    if as_json:
        output._json_output(report)
    elif findings:
        for item in findings:
            print(
                f"  ! {item['worktree_id']}: session {item['session_id']} "
                f"(is_head={item['is_head']}) — {item['reason']} ({item['recorded_cwd']})"
            )
    else:
        output.ok(f"No foreign-CWD session registrations found on '{record.worktree_id}'")
    return 0
