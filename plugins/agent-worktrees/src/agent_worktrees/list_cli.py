"""List/read CLI surfaces extracted from ``__main__``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar, cast

from . import config as cfg
from . import output
from . import git_ops, list_cache, profile_assignment, reclaim, sessions, tracking
from . import status_monitor_runtime
from .list_arguments import add_parsers as add_parsers

_F = TypeVar("_F", bound=Callable[..., Any])


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: _F) -> _F:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(_F, candidate)
    return local


def _build_active_paths(*args: Any, **kwargs: Any) -> set[str]:
    return cast(set[str], _core()._build_active_paths(*args, **kwargs))


def _classify_one_record(*args: Any, **kwargs: Any) -> Any:
    return _core()._classify_one_record(*args, **kwargs)


def _classify_records(*args: Any, **kwargs: Any) -> Any:
    return _core()._classify_records(*args, **kwargs)


def _status_monitor_enabled(*args: Any, **kwargs: Any) -> bool:
    return bool(_core_helper("_status_monitor_enabled", status_monitor_runtime._status_monitor_enabled)(*args, **kwargs))


def _ensure_status_monitor(*args: Any, **kwargs: Any) -> Any:
    return _core_helper("_ensure_status_monitor", status_monitor_runtime._ensure_status_monitor)(*args, **kwargs)


def _worktree_to_dict(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return cast(dict[str, Any], _core()._worktree_to_dict(*args, **kwargs))


def resolve_worktree_id_by_codename(*args: Any, **kwargs: Any) -> str | None:
    return cast(str | None, _core().resolve_worktree_id_by_codename(*args, **kwargs))


def _cmd_list_stream(args: argparse.Namespace, records: list[tracking.WorktreeRecord]) -> int:
    """Emit the worktree listing as newline-delimited JSON for the Picker's
    streaming SSH consumer -- one JSON object per line, each flushed immediately.

    Frame order (mirrors the two-phase load, collapsed into one connection):

    - ``{"type":"begin","count":N}`` -- so the reader knows the roster size.
    - ``{"type":"worktree","phase":"fast","wt":{...}}`` per record, with **no**
      git classification, so enumeration paints at once.
    - when ``--classify`` is set, ``{"type":"worktree","phase":"classified",
      "wt":{...}}`` per record as its git state is computed (streamed one at a
      time via :func:`_classify_one_record`), so rows upgrade progressively
      instead of after a terminal blob.
    - ``{"type":"done","count":N}``.

    Each line is a standalone object written to the real stdout and flushed, so a
    reader over SSH sees rows as they are produced rather than all at the end."""
    out = sys.__stdout__
    assert out is not None

    def emit(obj: dict[str, Any]) -> None:
        out.write(json.dumps(obj, default=str))
        out.write("\n")
        out.flush()

    mux_map: dict[str, sessions.MuxInfo] = {}
    if getattr(args, "mux_details", False):
        mux_map = sessions.mux_status_for_display([r.worktree_id for r in records])
    session_ctx = sessions.scan_sessions_fast(records)
    bare_orphan_wts: set[str] | None = None

    def to_dict(
        rec: tracking.WorktreeRecord,
        state_info: git_ops.WorktreeStateInfo | None,
    ) -> dict[str, Any]:
        wt = _worktree_to_dict(
            rec,
            mux_info=mux_map.get(rec.worktree_id),
            session_ctx=session_ctx,
            state_info=state_info,
            bare_orphan_wts=bare_orphan_wts,
            include_profile_assignment_history=getattr(args, "profile_assignment_history", False),
        )
        title = wt.get("title")
        if not title or title == "null":
            wt["title"] = session_ctx.latest_summary.get(sessions._normalize_path(rec.worktree_path))
        return wt

    emit({"type": "begin", "version": getattr(_core(), "_JSON_SCHEMA_VERSION"), "count": len(records)})
    if getattr(args, "mux_details", False):
        try:
            bare_orphan_wts = reclaim.bare_orphan_worktree_ids()
        except Exception:
            bare_orphan_wts = None
    from . import delegate_cli

    delegate_overlay = delegate_cli.delegate_graph_overlays([
        {
            "id": rec.worktree_id,
            **rec.machine_fields,
            "repo": rec.repo,
            "path": rec.worktree_path,
            "status": rec.status,
            **(
                {"caller_worktree": rec.caller_worktree}
                if rec.caller_worktree
                else {}
            ),
        }
        for rec in records
    ])
    with getattr(cfg, "cached_load_config_scope")():
        for rec in records:
            wt = to_dict(rec, None)
            wt.update(delegate_overlay.get(rec.worktree_id, {}))
            emit({"type": "worktree", "phase": "fast", "wt": wt})
        if getattr(args, "classify", False):
            config = cfg.load_config()
            repo = config.default_repo
            active_paths = _build_active_paths(records, session_ctx)
            from .picker_support.data_local import _stamp_from_raw

            for rec in records:
                info = _classify_one_record(
                    rec, repo=repo, active_paths=active_paths, session_ctx=session_ctx
                )
                wt = to_dict(rec, info)
                _stamp_from_raw(rec, wt, session_ctx)
                wt.update(delegate_overlay.get(rec.worktree_id, {}))
                emit({"type": "worktree", "phase": "classified", "wt": wt})
    emit({"type": "done", "count": len(records)})
    return 0


def _list_records_for_args(args: argparse.Namespace) -> list[tracking.WorktreeRecord]:
    """Load the filtered record set shared by ``list`` and daemon cache warm."""
    tracking_path = cfg.tracking_dir()
    status_filter = None if args.tracking_status == "all" else args.tracking_status

    if getattr(args, "include_other_platforms", False):
        platform_filter = None
    else:
        platform_filter = cfg.detect_platform()

    records = tracking.list_records(
        tracking_path,
        status_filter=status_filter,
        platform_filter=platform_filter,
    )

    if not getattr(args, "all", False):
        records = [
            r
            for r in records
            if r.status != "archived"
            and r.worktree_path
            and Path(r.worktree_path).exists()
            and (Path(r.worktree_path) / ".git").exists()
        ]
    return records


def _filter_list_worktree(
    records: list[tracking.WorktreeRecord], raw_id: str,
) -> list[tracking.WorktreeRecord]:
    """Restrict list records to one exact or unique-suffix worktree id."""
    exact = [rec for rec in records if rec.worktree_id == raw_id]
    if exact:
        return exact
    matches = [rec for rec in records if rec.worktree_id.endswith(raw_id)]
    if len(matches) > 1:
        ids = ", ".join(sorted(rec.worktree_id[-12:] for rec in matches))
        raise ValueError(f"Ambiguous short ID '{raw_id}' matches {len(matches)} worktrees: {ids}")
    return matches


def _refresh_list_record(
    rec: tracking.WorktreeRecord, *, strict: bool = False,
) -> tracking.WorktreeRecord | None:
    """Repair and refresh one record before an explicit Picker row read."""
    if strict:
        from . import record_liveness_refresh

        refresh = cast(
            Callable[[tracking.WorktreeRecord], tracking.WorktreeRecord | None],
            record_liveness_refresh.refresh_record,
        )
        return refresh(rec)
    if getattr(rec, "sessions", None) is None:
        try:
            from .record_liveness_refresh import initialize_registry

            discovered = sessions.backfill_sessions([rec])
            if not initialize_registry(rec, discovered.get(rec.worktree_id, [])):
                return None
        except Exception:
            pass

    try:
        bridge_live = rec.worktree_id in reclaim.live_bridge_worktrees()
        bound_live = (
            bool(reclaim.resolve_bound_copilots(worktree_id=rec.worktree_id)) or bridge_live
        )
        mux_info = sessions.mux_status_many([rec.worktree_id]).get(rec.worktree_id)
        mux_live = bool(mux_info and mux_info.exists)
        now = datetime.now().isoformat(timespec="seconds")
        rec.bound_live = bound_live
        rec.bound_live_at = now
        rec.mux_live = mux_live
        rec.mux_live_at = now
        tracking.stamp_bound_live(rec.worktree_id, bound_live)
        tracking.stamp_mux_live(rec.worktree_id, mux_live, sync=True)
    except Exception:
        pass
    return rec


def _list_error(args: argparse.Namespace, message: str) -> int:
    """Render list argument errors in the caller's selected output mode."""
    if getattr(args, "json", False) or getattr(args, "stream", False):
        return output._json_error(message)
    output.err(message)
    return 1


def _list_selection_key(args: argparse.Namespace) -> tuple[str, bool, bool]:
    return (
        getattr(args, "tracking_status", "all"),
        bool(getattr(args, "include_other_platforms", False)),
        bool(getattr(args, "all", False)),
    )


@dataclass
class _ListEnrichment:
    records: list[tracking.WorktreeRecord]
    selection: tuple[str, bool, bool]
    session_ctx: sessions.SessionContext | None = None
    mux_map: dict[str, sessions.MuxInfo] | None = None
    state_map: dict[str, git_ops.WorktreeStateInfo] | None = None
    reclaim_observation: tuple[set[str] | None, set[str] | None] | None = None


def _unavailable_session_context(
    records: list[tracking.WorktreeRecord],
) -> sessions.SessionContext:
    """Build a SessionContext marking every record's path as unobserved."""
    ctx = sessions.SessionContext()
    for rec in records:
        if rec.worktree_path:
            ctx.unavailable_paths.add(sessions._normalize_path(rec.worktree_path))
    return ctx


_DEFAULT_MUX_STATUS_FOR_DISPLAY = sessions.mux_status_for_display


def _mux_status_bounded(
    wt_ids: list[str],
    deadline: Any,
) -> tuple[dict[str, sessions.MuxInfo], bool]:
    """Observe display mux status within *deadline*, degrading unprocessed rows."""
    if not wt_ids:
        return {}, False
    if deadline is None:
        return sessions.mux_status_for_display(wt_ids), False
    if deadline.expired():
        return {wt_id: sessions.MuxInfo(observed=False) for wt_id in wt_ids}, True
    # Respect test monkeypatches of sessions.mux_status_for_display.
    if sessions.mux_status_for_display is not _DEFAULT_MUX_STATUS_FOR_DISPLAY:
        return sessions.mux_status_for_display(wt_ids), False
    import platform as _platform

    if _platform.system() == "Windows":
        from .psmux_observation import display_status

        budget = deadline.capped(5.0, floor=0.2)
        if budget <= 0.0:
            return {wt_id: sessions.MuxInfo(observed=False) for wt_id in wt_ids}, True
        return display_status(wt_ids, timeout=budget), deadline.expired()

    # POSIX: one bounded batch query, then per-worktree fallback bounded by deadline.
    budget = deadline.capped(5.0, floor=0.2)
    all_sessions = sessions._list_mux_sessions(timeout=budget) if budget > 0.0 else None
    result: dict[str, sessions.MuxInfo] = {}
    if all_sessions is not None:
        for wt_id in wt_ids:
            sess_name = sessions.mux_session_name(wt_id)
            if sess_name in all_sessions:
                result[wt_id] = sessions.MuxInfo(exists=True, clients=all_sessions[sess_name])
            else:
                result[wt_id] = sessions.MuxInfo(exists=False, clients=0)
        return result, False
    degraded = False
    for wt_id in wt_ids:
        rem = deadline.capped(5.0, floor=0.0)
        if rem <= 0.0:
            result[wt_id] = sessions.MuxInfo(observed=False)
            degraded = True
            continue
        try:
            exists = sessions.has_mux_session(wt_id, strict=True, timeout=rem)
            result[wt_id] = sessions.MuxInfo(exists=exists, clients=None)
        except Exception:
            result[wt_id] = sessions.MuxInfo(observed=False)
            degraded = True
    return result, degraded


def _classify_records_bounded(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext,
    *,
    daemon_filters: dict[str, Any],
    cleanup_owner: Any,
    deadline: Any,
) -> tuple[dict[str, git_ops.WorktreeStateInfo], bool]:
    """Classify records within *deadline*, marking unprocessed records UNKNOWN."""
    if deadline is None:
        return (
            cast(
                dict[str, git_ops.WorktreeStateInfo],
                _classify_records(
                    records, session_ctx, daemon_filters=daemon_filters,
                    **({"cleanup_owner": cleanup_owner} if cleanup_owner is not None else {}),
                ),
            ),
            False,
        )
    if deadline.expired():
        return (
            {
                rec.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
                for rec in records
            },
            True,
        )
    # If tests patched _classify_records on list_cli or __main__, respect it directly.
    if _classify_records is not _DEFAULT_CLASSIFY_RECORDS or vars(_core()).get("_classify_records") is not _DEFAULT_CORE_CLASSIFY_RECORDS:
        return (
            cast(
                dict[str, git_ops.WorktreeStateInfo],
                _classify_records(
                    records, session_ctx, daemon_filters=daemon_filters,
                    **({"cleanup_owner": cleanup_owner} if cleanup_owner is not None else {}),
                ),
            ),
            False,
        )
    try:
        repo = cfg.load_config()
    except Exception:
        return (
            {
                rec.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
                for rec in records
            },
            True,
        )
    active_paths = _build_active_paths(records, session_ctx)
    state_map: dict[str, git_ops.WorktreeStateInfo] = {}
    degraded = False
    for rec in records:
        if deadline.expired():
            state_map[rec.worktree_id] = git_ops.WorktreeStateInfo(
                state=git_ops.WorktreeState.UNKNOWN,
            )
            degraded = True
            continue
        state_map[rec.worktree_id] = cast(
            git_ops.WorktreeStateInfo,
            _classify_one_record(
                rec, repo=repo, active_paths=active_paths, session_ctx=session_ctx,
            ),
        )
    return state_map, degraded


_DEFAULT_CLASSIFY_RECORDS = _classify_records
_DEFAULT_CORE_CLASSIFY_RECORDS = vars(_core()).get("_classify_records")


def _build_list_json_payload(
    args: argparse.Namespace,
    records: list[tracking.WorktreeRecord],
    *,
    stamp_session_state: bool = True,
    enrichment: _ListEnrichment | None = None,
    cleanup_owner: Any = None,
    deadline: Any = None,
) -> dict[str, Any]:
    """Build the enriched JSON listing without reading or writing its cache."""
    if enrichment is not None and stamp_session_state:
        raise ValueError("Shared list enrichment cannot stamp session state.")
    selection = _list_selection_key(args)
    if enrichment is None:
        enrichment = _ListEnrichment(records, selection)
    elif enrichment.records is not records or enrichment.selection != selection:
        raise ValueError("List enrichment does not match the selected records.")
    deadline_degraded = False
    mux_map: dict[str, sessions.MuxInfo] = {}
    if getattr(args, "mux_details", False):
        if enrichment.mux_map is None:
            wt_ids = [rec.worktree_id for rec in records]
            enrichment.mux_map, mux_degraded = _mux_status_bounded(wt_ids, deadline)
            deadline_degraded = deadline_degraded or mux_degraded
        mux_map = enrichment.mux_map
    if enrichment.session_ctx is None:
        if deadline is not None and deadline.expired():
            enrichment.session_ctx = _unavailable_session_context(records)
            deadline_degraded = True
        else:
            enrichment.session_ctx = sessions.scan_sessions_fast(records)
    session_ctx = enrichment.session_ctx
    state_map: dict[str, git_ops.WorktreeStateInfo] = {}
    if getattr(args, "classify", False):
        if enrichment.state_map is None:
            daemon_filters = {
                "status_filter": (None if args.tracking_status == "all" else args.tracking_status),
                "platform_filter": (
                    None if getattr(args, "include_other_platforms", False) else cfg.detect_platform()
                ),
                "all": bool(getattr(args, "all", False)),
            }
            enrichment.state_map, classify_degraded = _classify_records_bounded(
                records, session_ctx, daemon_filters=daemon_filters,
                cleanup_owner=cleanup_owner, deadline=deadline,
            )
            deadline_degraded = deadline_degraded or classify_degraded
        state_map = enrichment.state_map
    if cleanup_owner is not None and cleanup_owner.observation_blocked(cfg.project_name()):
        from .push_timeout import ObservationCleanupPending
        raise ObservationCleanupPending("list observation cleanup pending")
    uncertain_windows = git_ops._windows_observation() and any(
        info.state == git_ops.WorktreeState.UNKNOWN for info in state_map.values()
    )
    bare_orphan_wts: set[str] | None = None
    bridge_live_wts: set[str] | None = None
    if getattr(args, "mux_details", False) and not uncertain_windows:
        if enrichment.reclaim_observation is None:
            if deadline is not None and deadline.expired():
                bare_orphan_wts = None
                bridge_live_wts = None
                deadline_degraded = True
            else:
                try:
                    bare_orphan_wts = reclaim.bare_orphan_worktree_ids()
                except Exception:
                    bare_orphan_wts = None
                if deadline is not None and deadline.expired():
                    bridge_live_wts = None
                    deadline_degraded = True
                else:
                    try:
                        bridge_live_wts = reclaim.live_bridge_worktrees()
                    except Exception:
                        bridge_live_wts = None
            enrichment.reclaim_observation = bare_orphan_wts, bridge_live_wts
        bare_orphan_wts, bridge_live_wts = enrichment.reclaim_observation
    with getattr(cfg, "cached_load_config_scope")():
        worktrees = [
            _worktree_to_dict(
                rec,
                mux_info=mux_map.get(rec.worktree_id),
                session_ctx=session_ctx,
                state_info=state_map.get(rec.worktree_id),
                bare_orphan_wts=bare_orphan_wts,
                bridge_live_wts=bridge_live_wts,
                include_profile_assignment_history=getattr(args, "profile_assignment_history", False),
            )
            for rec in records
        ]
        for wt_dict, rec in zip(worktrees, records, strict=True):
            title = wt_dict.get("title")
            if not title or title == "null":
                norm = sessions._normalize_path(rec.worktree_path)
                title = session_ctx.latest_summary.get(norm)
            wt_dict["title"] = title
        from . import delegate_cli

        delegate_cli.annotate_delegate_graph(worktrees)
        if (
            getattr(args, "classify", False)
            and stamp_session_state
            and not uncertain_windows
            and not deadline_degraded
        ):
            from .picker_support.data_local import _stamp_from_raw

            for wt_dict, rec in zip(worktrees, records, strict=True):
                _stamp_from_raw(rec, wt_dict, session_ctx)
    return {"worktrees": worktrees}


def _warm_list_cache_for_active_project(*, interval: float = 15, cleanup_owner: Any = None) -> int:
    """Refresh exact, recently requested list shapes for the active project."""
    if list_cache.ttl_seconds() <= 0:
        return 0
    project = cfg.project_name()
    if cleanup_owner is not None and cleanup_owner.observation_blocked(project):
        return 0
    warmed = 0
    enrichments: dict[tuple[str, bool, bool], _ListEnrichment] = {}
    for demand in list_cache.recent_demands(project):
        if cleanup_owner is not None and cleanup_owner.observation_blocked(project):
            break
        shape = demand["args"]
        args = argparse.Namespace(
            json=True,
            stream=False,
            cache_only=False,
            glance=False,
            fresh=True,
            tracking_status=demand.get("tracking_status", "all"),
            **shape,
        )
        selection = _list_selection_key(args)
        enrichment = enrichments.get(selection)
        if enrichment is None:
            records = _core_helper("_list_records_for_args", _list_records_for_args)(args)
            enrichment = _ListEnrichment(records, selection)
            enrichments[selection] = enrichment
        with getattr(cfg, "cached_load_config_scope")():
            payload = _core_helper("_build_list_json_payload", _build_list_json_payload)(
                args, enrichment.records, stamp_session_state=False, enrichment=enrichment,
                **({"cleanup_owner": cleanup_owner} if cleanup_owner is not None else {}),
            )
        with cleanup_owner.observation_scope(project) if cleanup_owner is not None else nullcontext(False) as blocked:
            if blocked:
                break
            list_cache.write(
                demand["key"],
                payload,
                fresh_for=list_cache.resident_fresh_for(interval),
            )
            warmed += 1
    return warmed


def cmd_list(args: argparse.Namespace) -> int:
    """List worktrees from tracking records."""
    from . import list_watchdog

    guard_active = bool(getattr(args, "json", False)) and not bool(getattr(args, "follow", False))
    with list_watchdog.list_guard() if guard_active else nullcontext(None) as list_deadline:
        return _cmd_list_impl(args, list_deadline=list_deadline)


def _cmd_list_impl(args: argparse.Namespace, *, list_deadline: Any = None) -> int:
    from . import list_inventory

    inv_error = list_inventory.validate_inventory_args(args)
    if inv_error is not None:
        return _core_helper("_list_error", _list_error)(args, inv_error)
    if getattr(args, "all_projects", False):
        return list_inventory.cmd_list_all_projects(args)
    if getattr(args, "follow", False) or getattr(args, "current", False) or getattr(
        args, "passive", False
    ) or (
        (getattr(args, "json", False) or getattr(args, "stream", False))
        and not getattr(args, "glance", False)
        and not getattr(args, "profile_assignment_history", False)
        and _status_monitor_enabled()
    ):
        from .worktrees_client import emit_current

        if list_deadline is not None and not getattr(args, "follow", False):
            try:
                return emit_current(args, deadline_at=list_deadline.deadline)
            except TypeError:
                return emit_current(args)
        return emit_current(args)
    if getattr(args, "stream", False) and list_inventory.has_inventory_transforms(args):
        return _core_helper("_list_error", _list_error)(
            args,
            "legacy --stream mode cannot be combined with inventory filter/sort flags",
        )
    _lc_key = None
    _project = None
    if (
        args.json
        and not getattr(args, "cache_only", False)
        and not getattr(args, "stream", False)
        and not getattr(args, "glance", False)
        and not getattr(args, "worktree_id", None)
        and not getattr(args, "codename", None)
        and not getattr(args, "refresh", False)
    ):
        _project = cfg.project_name()
        _lc_key = list_cache.cache_key(
            args,
            project=_project,
            tracking_status=getattr(args, "tracking_status", "all"),
        )
        list_cache.note_demand(
            _lc_key,
            args,
            project=_project,
            tracking_status=getattr(args, "tracking_status", "all"),
        )
        if not getattr(args, "fresh", False):
            cached = list_cache.read_fresh(_lc_key)
            if cached is not None and (
                getattr(args, "all", False)
                or (
                    isinstance(cached["worktrees"], list)
                    and all(isinstance(row, dict) and row.get("status") != "archived"
                            for row in cached["worktrees"])
                )
            ) and (
                not getattr(args, "not_final", False)
                or (
                    isinstance(cached["worktrees"], list)
                    and all(isinstance(row, dict) and isinstance(row.get("closure"), dict)
                            for row in cached["worktrees"])
                )
            ):
                emitted = dict(cached)
                emitted["worktrees"] = list_inventory.apply_filters_and_sort(
                    list(cached["worktrees"]), args,
                )
                output._json_output(emitted)
                return 0
        if _status_monitor_enabled():
            _ensure_status_monitor()
    records = _core_helper("_list_records_for_args", _list_records_for_args)(args)
    worktree_id = getattr(args, "worktree_id", None)
    codename_arg = getattr(args, "codename", None)
    if codename_arg and not worktree_id:
        resolved_id = resolve_worktree_id_by_codename(codename_arg)
        if resolved_id is None:
            records = []
        else:
            worktree_id = resolved_id
    if worktree_id:
        try:
            records = _core_helper("_filter_list_worktree", _filter_list_worktree)(
                records, worktree_id
            )
        except ValueError as error:
            return _core_helper("_list_error", _list_error)(args, str(error))
    if getattr(args, "refresh", False):
        if not worktree_id:
            return _core_helper("_list_error", _list_error)(args, "--refresh requires --worktree-id")
        if records:
            _core_helper("_refresh_list_record", _refresh_list_record)(records[0])

    if getattr(args, "glance", False):
        profile_assignment.maintain()
        from . import list_views_cli

        return list_views_cli.cmd_list_glance(records)

    if getattr(args, "stream", False):
        if list_inventory.has_inventory_transforms(args):
            return _core_helper("_list_error", _list_error)(
                args,
                "legacy --stream mode cannot be combined with inventory filter/sort flags",
            )
        profile_assignment.maintain()
        return _core_helper("_cmd_list_stream", _cmd_list_stream)(args, records)

    if args.json:
        if getattr(args, "cache_only", False):
            from .picker_support.data_local import _overlay_cached_state
            from . import delegate_cli

            mux_snapshot = None
            if getattr(args, "mux_details", False):
                mux_snapshot = sessions._list_mux_sessions()
                if mux_snapshot is None:
                    with output.stdout_to_stderr():
                        output.warn("Mux enumeration unavailable; cached listing has no live mux observation.")
            worktrees = []
            with getattr(cfg, "cached_load_config_scope")():
                for rec in records:
                    mux_info = None
                    if mux_snapshot is not None:
                        name = sessions.mux_session_name(rec.worktree_id)
                        mux_info = sessions.MuxInfo(
                            exists=name in mux_snapshot,
                            clients=mux_snapshot.get(name, 0),
                        )
                    raw = _worktree_to_dict(
                        rec,
                        mux_info=mux_info,
                        include_profile_assignment_history=getattr(
                            args, "profile_assignment_history", False
                        ),
                    )
                    if rec.session_summary and not (raw.get("title") and raw["title"] != "null"):
                        raw["title"] = rec.session_summary
                    _overlay_cached_state(raw, rec)
                    if getattr(args, "not_final", False):
                        list_inventory.attach_local_closure(raw, rec, allow_git_probe=False)
                    worktrees.append(raw)
            delegate_cli.annotate_delegate_graph(worktrees)
            worktrees = list_inventory.apply_filters_and_sort(worktrees, args)
            output._json_output({"worktrees": worktrees})
            return 0
        profile_assignment.maintain()
        with getattr(cfg, "cached_load_config_scope")():
            builder = _core_helper("_build_list_json_payload", _build_list_json_payload)
            if builder is _build_list_json_payload and list_deadline is not None:
                _payload = builder(args, records, deadline=list_deadline)
            else:
                _payload = builder(args, records)
        if _lc_key and not (
            (list_deadline is not None and list_deadline.expired())
            or (
                git_ops._windows_observation()
                and any(row.get("state") == "unknown" for row in _payload["worktrees"])
            )
        ):
            list_cache.write(_lc_key, _payload)
        emitted_payload = dict(_payload)
        raw_rows = list(_payload["worktrees"])
        if getattr(args, "not_final", False) and len(raw_rows) == len(records):
            for row, rec in zip(raw_rows, records):
                list_inventory.attach_local_closure(row, rec)
        emitted_payload["worktrees"] = list_inventory.apply_filters_and_sort(
            raw_rows, args,
        )
        output._json_output(emitted_payload)
        return 0

    if not records:
        profile_assignment.maintain()
        print("No tracked worktrees.")
        return 0

    profile_assignment.maintain()
    session_ctx = sessions.scan_sessions_fast(records)
    if list_inventory.has_inventory_transforms(args):
        active_paths = {
            sessions._normalize_path(p) for p in session_ctx.active_sessions
        }
        records = list_inventory.filter_and_sort_records(
            records, args, active_paths=active_paths,
        )
        if not records:
            print("No tracked worktrees.")
            return 0

    print()
    print(f"{'ID':<42} {'Status':<12} {'Platform':<8} Title")
    print(f"{'─' * 41:<42} {'─' * 11:<12} {'─' * 7:<8} {'─' * 30}")
    for rec in records:
        short_id = rec.worktree_id[-12:] if len(rec.worktree_id) > 12 else rec.worktree_id
        title = rec.title if (rec.title and rec.title != "null") else None
        if not title:
            norm = sessions._normalize_path(rec.worktree_path)
            title = session_ctx.latest_summary.get(norm)
        if not title:
            title = "(none)"
        print(f"{short_id:<42} {rec.status:<12} {rec.platform:<8} {title}")

    print(f"\n{len(records)} worktree(s).")
    return 0
