"""Cross-project inventory, binding annotation, and composable filters for ``list`` (#16128)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from typing import Any

from . import config as cfg
from . import output, reciprocal_presentation, repos, tracking

AGENT_BOUND_STATES = frozenset({"bound-here", "handed-off"})
_WORKTREE_CAPABLE_CLASSES = frozenset({"worktree", "knowledge"})
_SORT_CHOICES = frozenset({"oldest", "newest"})
_INVENTORY_SELECTION_KEYS = frozenset({"agent_bound", "headless", "not_active", "not_final", "sort"})


def has_inventory_transforms(args: argparse.Namespace) -> bool:
    return bool(
        getattr(args, "agent_bound", False)
        or getattr(args, "headless", False)
        or getattr(args, "not_active", False)
        or getattr(args, "not_final", False)
        or getattr(args, "sort", None) is not None
    )


def describe_inventory_selection(args: argparse.Namespace) -> dict[str, Any] | None:
    """Return an explicit client-side inventory selection descriptor when active, else ``None``."""
    if not has_inventory_transforms(args):
        return None
    return {
        "agent_bound": bool(getattr(args, "agent_bound", False)),
        "headless": bool(getattr(args, "headless", False)),
        "not_active": bool(getattr(args, "not_active", False)),
        "not_final": bool(getattr(args, "not_final", False)),
        "sort": getattr(args, "sort", None),
    }


def validate_inventory_selection(value: object) -> dict[str, Any]:
    """Validate a client-side ``inventory_selection`` descriptor."""
    if not isinstance(value, dict) or set(value) != _INVENTORY_SELECTION_KEYS:
        raise ValueError("invalid inventory_selection descriptor")
    for key in ("agent_bound", "headless", "not_active", "not_final"):
        if type(value[key]) is not bool:
            raise ValueError(f"invalid inventory_selection.{key}")
    if value["agent_bound"] and value["headless"]:
        raise ValueError("inventory_selection cannot enable both agent_bound and headless")
    sort_val = value["sort"]
    if sort_val is not None and (not isinstance(sort_val, str) or sort_val not in _SORT_CHOICES):
        raise ValueError("invalid inventory_selection.sort")
    return value


def inventory_selection_filters_rows(selection: dict[str, Any]) -> bool:
    return bool(
        selection.get("agent_bound")
        or selection.get("headless")
        or selection.get("not_active")
        or selection.get("not_final")
    )


def row_matches_inventory_selection(row: dict[str, Any], selection: dict[str, Any]) -> bool:
    if selection.get("agent_bound") and row.get("agent_bound") is not True:
        return False
    if selection.get("headless") and row.get("agent_bound") is not False:
        return False
    if selection.get("not_active") and _is_active_row(row):
        return False
    if selection.get("not_final") and _is_final_row(row):
        return False
    return True


def validate_inventory_args(args: argparse.Namespace) -> str | None:
    """Return an error message if inventory flags are combined invalidly, else ``None``."""
    if getattr(args, "agent_bound", False) and getattr(args, "headless", False):
        return "--agent-bound and --headless are mutually exclusive"
    if getattr(args, "follow", False) and (
        getattr(args, "all_projects", False) or has_inventory_transforms(args)
    ):
        return "--follow cannot be combined with --all-projects or inventory filter/sort flags"
    if getattr(args, "glance", False) and has_inventory_transforms(args):
        return "--glance cannot be combined with inventory filter/sort flags"
    if getattr(args, "all_projects", False):
        for flag, attr in (
            ("--stream", "stream"),
            ("--refresh", "refresh"),
            ("--glance", "glance"),
            ("--codename", "codename"),
            ("--current", "current"),
            ("--passive", "passive"),
        ):
            if getattr(args, attr, False):
                return f"--all-projects cannot be combined with {flag}"
    return None


def annotate_row(row: dict[str, Any]) -> dict[str, Any]:
    """Attach top-level ``agent_bound`` and ``head_session_id`` derived from ``reciprocal_relation``."""
    rr = row.get("reciprocal_relation")
    binding = rr.get("binding") if isinstance(rr, dict) else None
    state = binding.get("state") if isinstance(binding, dict) else None
    is_bound = state in AGENT_BOUND_STATES
    raw_sid = binding.get("session_id") if isinstance(binding, dict) else None
    head_sid = raw_sid if (is_bound and isinstance(raw_sid, str) and raw_sid.strip()) else None
    row["agent_bound"] = is_bound
    row["head_session_id"] = head_sid
    return row


def _row_closure_labels(row: dict[str, Any]) -> tuple[str, str, bool]:
    closure = row.get("closure")
    if not isinstance(closure, dict):
        state = str(row.get("state") or "").upper()
        return state, state, False
    label = str(closure.get("label") or "").upper()
    display = closure.get("display")
    display_label = (
        str(display.get("label") or "").upper()
        if isinstance(display, dict)
        else label
    )
    inner = closure.get("closure")
    fresh_final = bool(isinstance(inner, dict) and inner.get("final") is True)
    return label, display_label, fresh_final


def _is_active_row(row: dict[str, Any]) -> bool:
    if (
        row.get("session_lock_live") is True
        or row.get("session_bound_live") is True
        or row.get("session_bridge_live") is True
    ):
        return True
    label, display_label, _fresh_final = _row_closure_labels(row)
    state = str(row.get("state") or "").upper()
    return "ACTIVE" in (label, display_label, state)


def _is_final_row(row: dict[str, Any]) -> bool:
    label, display_label, fresh_final = _row_closure_labels(row)
    return fresh_final or label == "FINAL" or display_label == "FINAL"


def attach_local_closure(
    row: dict[str, Any],
    rec: tracking.WorktreeRecord,
    *,
    allow_git_probe: bool = True,
    downstream_observation: Any = None,
) -> None:
    """Attach a bounded cached closure descriptor to ``row`` when absent."""
    if isinstance(row.get("closure"), dict):
        return
    from . import closure_descriptor, downstream_obligations, finalized_checkout, git_ops, prune, session_lease

    raw_state = str(row.get("state") or rec.git_state or "").strip().lower()
    state_map = {member.value: member for member in git_ops.WorktreeState}
    git_state = state_map.get(raw_state)
    if git_state is None:
        git_state = (
            git_ops.WorktreeState.COMPLETED
            if rec.status == "finalized"
            else git_ops.WorktreeState.UNKNOWN
        )
    dirty_val = row.get("dirty")
    dirty = dirty_val if isinstance(dirty_val, int) else (1 if git_state == git_ops.WorktreeState.DIRTY else 0)
    if git_state == git_ops.WorktreeState.DIRTY and dirty == 0:
        dirty = 1
    info = git_ops.WorktreeStateInfo(state=git_state, dirty=dirty)
    turns_val = row.get("turn_count")
    turns = turns_val if isinstance(turns_val, int) else (rec.session_turns or 0)
    disp = prune.cleanup_disposition(rec, info, turn_count=turns)
    stamp = rec.finalized_checkout
    has_stamp = isinstance(stamp, dict) and isinstance(stamp.get("head"), str) and bool(stamp["head"])
    finalized_current = (
        dirty == 0
        and git_state in (git_ops.WorktreeState.COMPLETED, git_ops.WorktreeState.ACTIVE)
        and (finalized_checkout.matches(rec) if allow_git_probe else has_stamp)
    )
    desc = closure_descriptor.assemble_closure_descriptor(
        rec,
        info,
        disp,
        held_claims=session_lease.effective_held_claim_count(rec),
        open_follow_ups=tracking.effective_open_follow_up_count(rec),
        evidence_mode="cached",
        turn_count=turns,
        cross_machine_claims=prune.cross_machine_claim_count(rec),
        finalized_checkout_current=finalized_current,
        settled_sessions=session_lease.effective_settled_session_count(rec),
        downstream=downstream_obligations.project(
            rec, git_state, observation=downstream_observation,
        ),
    )
    row["closure"] = desc.to_dict()


def _started_at_instant(raw: object) -> tuple[int, datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return (1, datetime.max.replace(tzinfo=timezone.utc))
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return (1, datetime.max.replace(tzinfo=timezone.utc))
    if dt.tzinfo is None:
        dt = dt.astimezone().astimezone(timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return (0, dt)


def apply_filters_and_sort(
    rows: list[dict[str, Any]],
    args: argparse.Namespace,
) -> list[dict[str, Any]]:
    """Annotate, filter, and sort emitted JSON worktree rows without mutating callers' inputs."""
    force_annotate = bool(
        getattr(args, "all_projects", False) or has_inventory_transforms(args)
    )
    annotated: list[dict[str, Any]] = []
    for raw_row in rows:
        copied = dict(raw_row)
        if force_annotate or "reciprocal_relation" in copied:
            annotate_row(copied)
        annotated.append(copied)
    filtered: list[dict[str, Any]] = []
    want_bound = bool(getattr(args, "agent_bound", False))
    want_headless = bool(getattr(args, "headless", False))
    not_active = bool(getattr(args, "not_active", False))
    not_final = bool(getattr(args, "not_final", False))
    for row in annotated:
        if want_bound and not row.get("agent_bound"):
            continue
        if want_headless and row.get("agent_bound"):
            continue
        if not_active and _is_active_row(row):
            continue
        if not_final and _is_final_row(row):
            continue
        filtered.append(row)

    sort_mode = getattr(args, "sort", None)
    if sort_mode == "oldest":
        filtered.sort(
            key=lambda row: (
                _started_at_instant(row.get("started_at")),
                str(row.get("repo") or ""),
                str(row.get("id") or ""),
            )
        )
    elif sort_mode == "newest":
        # Put valid timestamps newest-first, missing/unparseable timestamps last.
        filtered.sort(
            key=lambda row: (
                _started_at_instant(row.get("started_at"))[0],
                -_started_at_instant(row.get("started_at"))[1].timestamp()
                if _started_at_instant(row.get("started_at"))[0] == 0
                else 0.0,
                str(row.get("repo") or ""),
                str(row.get("id") or ""),
            )
        )
    return filtered


def filter_and_sort_records(
    records: list[tracking.WorktreeRecord],
    args: argparse.Namespace,
    *,
    active_paths: set[str] | None = None,
) -> list[tracking.WorktreeRecord]:
    """Apply binding/closure filters and ordering to tracking records for text-mode ``list``."""
    from . import sessions

    want_bound = bool(getattr(args, "agent_bound", False))
    want_headless = bool(getattr(args, "headless", False))
    not_active = bool(getattr(args, "not_active", False))
    not_final = bool(getattr(args, "not_final", False))
    selected: list[tracking.WorktreeRecord] = []
    for rec in records:
        rr = reciprocal_presentation.derive(rec, [])
        binding = rr.get("binding") if isinstance(rr, dict) else None
        is_bound = isinstance(binding, dict) and binding.get("state") in AGENT_BOUND_STATES
        if want_bound and not is_bound:
            continue
        if want_headless and is_bound:
            continue
        if not_active:
            from . import list_cli

            norm = sessions._normalize_path(rec.worktree_path) if rec.worktree_path else ""
            fresh_hint = getattr(list_cli._core(), "_fresh_bound_live_hint", None)
            bound_live_fresh = bool(fresh_hint(rec)) if callable(fresh_hint) else False
            if (
                (active_paths and norm in active_paths)
                or (rec.git_state or "").lower() == "active"
                or bound_live_fresh
            ):
                continue
        if not_final:
            probe_row: dict[str, Any] = {
                "state": rec.git_state or "",
                "turn_count": rec.session_turns or 0,
            }
            attach_local_closure(probe_row, rec, allow_git_probe=False)
            if _is_final_row(probe_row):
                continue
        selected.append(rec)

    sort_mode = getattr(args, "sort", "default") or "default"
    if sort_mode == "oldest":
        selected.sort(
            key=lambda rec: (
                _started_at_instant(rec.started_at),
                rec.repo or "",
                rec.worktree_id,
            )
        )
    elif sort_mode == "newest":
        selected.sort(
            key=lambda rec: (
                _started_at_instant(rec.started_at)[0],
                -_started_at_instant(rec.started_at)[1].timestamp()
                if _started_at_instant(rec.started_at)[0] == 0
                else 0.0,
                rec.repo or "",
                rec.worktree_id,
            )
        )
    return selected


def discover_worktree_projects() -> list[str]:
    """Return sorted unique names of registered worktree-capable and adopted projects."""
    names: set[str] = set()
    try:
        registry = repos.read_registry()
        for name, entry in registry.repos.items():
            if getattr(entry, "repo_class", "") in _WORKTREE_CAPABLE_CLASSES:
                names.add(name)
    except Exception:
        pass
    try:
        names.update(repos._adopted_project_names())
    except Exception:
        pass
    return sorted(names)


def _rows_from_tracking_fallback(
    project: str,
    args: argparse.Namespace,
) -> list[dict[str, Any]]:
    """Build cached worktree rows directly from local tracking YAML for one project."""
    from . import list_cli
    from .picker_support.data_local import _overlay_cached_state

    records = list_cli._list_records_for_args(args)
    worktree_id = getattr(args, "worktree_id", None)
    if worktree_id:
        records = list_cli._filter_list_worktree(records, worktree_id)
    rows: list[dict[str, Any]] = []
    with getattr(cfg, "cached_load_config_scope")():
        for rec in records:
            raw: dict[str, Any] = list_cli._worktree_to_dict(
                rec,
                include_profile_assignment_history=bool(
                    getattr(args, "profile_assignment_history", False)
                ),
            )
            if rec.session_summary and not (raw.get("title") and raw["title"] != "null"):
                raw["title"] = rec.session_summary
            _overlay_cached_state(raw, rec)
            attach_local_closure(raw, rec, allow_git_probe=False)
            if not raw.get("repo"):
                raw["repo"] = project
            rows.append(raw)
    return rows


def _read_project_rows(
    project: str,
    args: argparse.Namespace,
) -> tuple[list[dict[str, Any]], str, object]:
    """Read one project's rows via bounded passive read, falling back to local tracking."""
    from . import worktrees_client
    from .worktrees_projection_index import ProjectionError, ProjectionUnavailable
    from .worktrees_runtime import CONTRACT_VERSION

    use_roster = not getattr(args, "cache_only", False) and not getattr(
        args, "profile_assignment_history", False
    )
    if use_roster:
        try:
            tracking_status = getattr(args, "tracking_status", "all")
            request: dict[str, Any] = {
                "contract_version": CONTRACT_VERSION,
                "project": project,
                "worktree_id": getattr(args, "worktree_id", None),
                "codename": None,
                "status_filter": None if tracking_status == "all" else tracking_status,
                "platform_filter": (
                    None if getattr(args, "include_other_platforms", False)
                    else cfg.detect_platform()
                ),
                "include_missing": bool(getattr(args, "all", False)),
                "passive": True,
                "include_charter": True,
            }
            result = worktrees_client.read_current(request, recover=False)
            quality = str((result.get("projection") or {}).get("quality") or "current")
            source = "advisory" if quality == "advisory" or result.get("availability") else "resident"
            rows = [dict(row) for row in (result.get("worktrees") or [])]
            for row in rows:
                if not row.get("repo"):
                    row["repo"] = project
            return rows, source, result.get("reporting_context")
        except (OSError, ValueError, ProjectionError, ProjectionUnavailable):
            pass
    return _rows_from_tracking_fallback(project, args), "tracking", None


def cmd_list_all_projects(
    args: argparse.Namespace, *, deadline: float | None = None,
) -> int:
    """Enumerate worktrees across all registered worktree-class repositories."""
    projects = discover_worktree_projects()
    prior_project = cfg.active_project()
    combined: list[dict[str, Any]] = []
    project_summaries: list[dict[str, Any]] = []
    reporting_contexts: dict[str, object] = {}

    try:
        for project in projects:
            cfg.set_active_project(project)
            try:
                rows, source, reporting_context = _read_project_rows(project, args)
                reporting_contexts[project] = reporting_context
                filtered_proj = apply_filters_and_sort(rows, args)
                combined.extend(filtered_proj)
                project_summaries.append({
                    "project": project,
                    "status": "ok",
                    "source": source,
                    "count": len(filtered_proj),
                    "total_count": len(rows),
                })
            except Exception as exc:
                project_summaries.append({
                    "project": project,
                    "status": "error",
                    "error": str(exc),
                    "count": 0,
                })
    finally:
        cfg.set_active_project(prior_project)

    final_rows = apply_filters_and_sort(combined, args)
    if getattr(args, "json", False):
        from . import bridge_turn_evidence

        bridge_turn_evidence.annotate_list(
            final_rows, args, deadline=deadline,
            advisory_projects={p["project"] for p in project_summaries if p.get("source") == "advisory"},
            reporting_contexts=reporting_contexts,
        )
        output._json_output({
            "worktrees": final_rows,
            "count": len(final_rows),
            "projects": project_summaries,
        })
        return 0

    failed_projects = [p for p in project_summaries if p["status"] == "error"]
    for failed in failed_projects:
        output.warn(f"Project '{failed['project']}' failed: {failed.get('error', 'unknown error')}")
    if projects and len(failed_projects) == len(projects):
        output.err("All project reads failed; no inventory available.")
        return 1
    if not final_rows:
        print("No matching tracked worktrees across registered projects.")
        return 0
    print()
    print(f"{'Project':<24} {'ID':<32} {'Binding':<11} {'Label':<10} {'Started':<19} Title")
    print(f"{'─' * 23:<24} {'─' * 31:<32} {'─' * 10:<11} {'─' * 9:<10} {'─' * 18:<19} {'─' * 24}")
    for row in final_rows:
        proj = str(row.get("repo") or "")[:23]
        wid = str(row.get("id") or "")
        short_id = wid[-31:] if len(wid) > 31 else wid
        binding_tag = "agent-bound" if row.get("agent_bound") else "headless"
        label, display_label, _ = _row_closure_labels(row)
        shown_label = (display_label or label or str(row.get("status") or ""))[:9]
        started = str(row.get("started_at") or "")[:19]
        title = str(row.get("title") or "(none)")
        print(f"{proj:<24} {short_id:<32} {binding_tag:<11} {shown_label:<10} {started:<19} {title}")
    print()
    return 0
