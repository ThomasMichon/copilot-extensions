"""Owner-only enrollment of tracking, git, mux and session roster facts."""

from __future__ import annotations

import contextlib
import sys
import time
from collections import ChainMap
from collections.abc import Callable, Iterable, Iterator
from dataclasses import fields
from pathlib import Path
from typing import Any, Protocol, TypeVar

from . import config as cfg
from . import config_cache, display_observation_memo, reclaim, sessions, tracking, push_timeout, git_ops
from . import loop_governance, worktrees_incremental, worktrees_incremental_liveness
from .batch_classify import classify_records_for_producer, cleanup_error_scope
from .monitor_projection_cache import SegmentOwner
from .observation_progress import progress_scope
from .status_monitor_content import ContentOwner, refresh_content_segments
from machine_transport import detect_platform
from .worktrees_current_rows import materialize, selection_row
from .mux_list_result import MuxObservationUnavailable
from .worktrees_projection_index import ProjectionError, ProjectionUnavailable, SelectionIndex
from .worktrees_runtime import PublicationEpochChanged, WorktreesRuntime

_T = TypeVar("_T")
_EPOCH_CONFLICT_RETRIES = 2
_ROSTER_BUSY_WAIT_SECONDS = 12.0
_DEFAULT_LIST_RECORDS = tracking.list_records
_DEFAULT_BARE_ORPHAN_WTS = reclaim.bare_orphan_worktree_ids
_DEFAULT_LIVE_BRIDGE_WTS = reclaim.live_bridge_worktrees
_SELECTION_FIELDS = (
    "id", "path", "status", "machine", "platform", "machine_identity_version",
    "environment", "execution_machine", "checkout_present", "creation_nonce", "codename",
)


class ObservationOwner(SegmentOwner, Protocol):
    def run_observation(
        self, project: str, anchor: str | None, path: str | None, observe: Callable[[], _T],
    ) -> _T: ...


def recheck_publication(governance: Any, lifecycle_priority: Any) -> None:
    if lifecycle_priority.is_set():
        raise ProjectionUnavailable("current-roster publication yielded to lifecycle priority")
    loop_governance.recheck_status_monitor(governance, "pre-mutation:publish-roster")


def publish_project_rosters(
    projects: Iterable[str], *, interval: float, project_lock: contextlib.AbstractContextManager[Any] | None,
    lifecycle_priority: Any, governance: Any,
    segment_cache: ObservationOwner | None,
    config_cache_for_project: Callable[[str], config_cache.ConfigCacheSession] | None,
    roster_publisher: Callable[[], object] | None, warm_list_cache: Callable[..., object],
) -> None:
    from . import __main__ as core, config_cache

    with worktrees_incremental_liveness.sweep_liveness_scope():
        for project in sorted(projects):
            core._wait_for_lifecycle_priority(lifecycle_priority)
            with cfg.project_scope(project):
                try:
                    loop_governance.recheck_status_monitor(governance, "pre-mutation:warm-list-cache")
                    with config_cache.project_scope(config_cache_for_project, project):
                        if roster_publisher is not None:
                            roster_publisher()
                        else:
                            with project_lock if project_lock is not None else contextlib.nullcontext():
                                warm_list_cache(
                                    interval=interval,
                                    **({"cleanup_owner": segment_cache}
                                       if segment_cache is not None and git_ops._windows_observation() else {}),
                                )
                except loop_governance.StatusMonitorGovernanceDeferred:
                    raise
                except push_timeout.ObservationCleanupError as exc:
                    if segment_cache is None:
                        raise
                    segment_cache.retain_unclaimed_cleanup(project, None, exc)
                    if roster_publisher is not None:
                        print(f"current-roster publication failed for {project}: {exc}", file=sys.stderr)
                except Exception as exc:
                    if roster_publisher is not None:
                        print(f"current-roster publication failed for {project}: {exc}", file=sys.stderr)


def publish_active_project(
    runtime: WorktreesRuntime, *,
    observe_records: Callable[[str, list[tracking.WorktreeRecord]], object] | None = None,
    cleanup_owner: ObservationOwner | None = None, managed_mux_cache: Any = None,
    on_progress: Callable[[], None] | None = None, content_cache: ContentOwner | None = None,
    content_admitted: Callable[[], bool] | None = None,
    content_recheck: Callable[[], None] | None = None,
    publication_lock: contextlib.AbstractContextManager[Any] | None = None,
    publication_recheck: Callable[[], None] | None = None,
    retry_epoch_conflicts: int = 0,
    allow_incremental: bool | None = None,
    sweep_mode: str | None = None,
) -> int:
    """Publish existing facts, yielding between records when requested."""
    project = cfg.project_name()
    content_paths: set[str] | None = set() if content_cache is not None else None

    @contextlib.contextmanager
    def commit() -> Iterator[None]:
        with publication_lock if publication_lock is not None else contextlib.nullcontext():
            if publication_recheck is not None:
                publication_recheck()
            yield

    def run_once() -> int:
        epoch = runtime.publication_epoch(project)
        dep_epochs = runtime.snapshot_project_epochs()
        if content_paths is not None:
            content_paths.clear()

        def publish() -> int:
            with cleanup_error_scope(None if cleanup_owner is None else (lambda exc: cleanup_owner.retain_unclaimed_cleanup(project, None, exc))):
                return _publish_active_project(
                    runtime, project, observe_records=observe_records, managed_mux_cache=managed_mux_cache,
                    on_progress=on_progress, content_paths=content_paths,
                    publication_guard=commit,
                    expected_epoch=epoch,
                    dep_epochs_snapshot=dep_epochs,
                    allow_incremental=allow_incremental,
                    sweep_mode=sweep_mode,
                )

        if cleanup_owner is not None and git_ops._windows_observation():
            from .status_segment_cache import run_project_roster_observation

            return run_project_roster_observation(
                cleanup_owner, project, publish, wait_timeout=_ROSTER_BUSY_WAIT_SECONDS,
                wait_admitted=content_admitted, before_wait=publication_recheck,
            )
        return publish()

    retries = max(0, int(retry_epoch_conflicts))
    try:
        for attempt in range(retries + 1):
            try:
                count = run_once()
                break
            except PublicationEpochChanged:
                if attempt >= retries:
                    raise
                if publication_recheck is not None:
                    publication_recheck()
                time.sleep(0.05)
        # Content observations retain their own TTL and cleanup tickets.
        if content_cache is not None and content_paths is not None:
            refresh_content_segments(
                project, content_paths, content_cache,
                governance_deferred=loop_governance.StatusMonitorGovernanceDeferred,
                on_progress=on_progress,
                admitted=content_admitted, before_observation=content_recheck,
            )
    except Exception as exc:
        runtime.publication_failed(project, exc)
        raise

    # Best-effort freelist compaction runs off runtime and state locks after publication.
    maintain = getattr(runtime.store, "maintain_storage", None)
    if callable(maintain):
        elected_check = getattr(runtime, "_elected", None)

        def _maintenance_elected() -> bool:
            if callable(elected_check) and not elected_check():
                return False
            if publication_recheck is None:
                return True
            try:
                publication_recheck()
            except Exception:
                return False
            return True

        def _maintenance_yield() -> bool:
            return not bool(getattr(runtime, "_admitting", True))

        maintain(authority_check=_maintenance_elected, should_yield=_maintenance_yield)
    return count


def _safe_local_claim_target(
    claim: Any, owner_project: str, local_machine: str,
) -> tuple[str, str] | None:
    """Return ``(project, worktree_id)`` for a safe same-machine unsettled worktree claim."""
    if getattr(claim, "kind", None) != "worktree" or not getattr(claim, "is_unsettled", False):
        return None
    from .claims_transitive_cli import _is_safe_path_component

    parsed = tracking.parse_claim_ref(getattr(claim, "ref", ""))
    if parsed is None or not parsed.is_qualified:
        return None
    if not local_machine or parsed.machine != local_machine:
        return None
    target_proj = parsed.project or owner_project
    if not _is_safe_path_component(target_proj) or not _is_safe_path_component(parsed.worktree_id):
        return None
    if not cfg._PROJECT_NAME_RE.fullmatch(target_proj):
        return None
    return target_proj, parsed.worktree_id


def _collect_transitive_claim_projects(
    project: str, records: Iterable[tracking.WorktreeRecord],
    *, loaded_records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
) -> set[str]:
    """Return every same-machine descendant project reachable through unsettled worktree claims."""
    deps: set[str] = set()
    queue: list[tuple[str, str, str]] = []
    visited: set[tuple[str, str]] = set()
    for record in records:
        visited.add((project, record.worktree_id))
        local_machine = getattr(record, "execution_machine", "") or ""
        if not local_machine:
            continue
        for claim in getattr(record, "resources", ()) or ():
            target = _safe_local_claim_target(claim, project, local_machine)
            if target is None:
                continue
            target_proj, target_wid = target
            if target_proj != project:
                deps.add(target_proj)
            if (target_proj, target_wid) not in visited:
                queue.append((target_proj, target_wid, local_machine))
    while queue:
        cur_proj, cur_wid, local_machine = queue.pop()
        if (cur_proj, cur_wid) in visited:
            continue
        visited.add((cur_proj, cur_wid))
        key = (local_machine, cur_proj, cur_wid)
        child = loaded_records.get(key) if loaded_records is not None else None
        if child is None:
            try:
                candidate = cfg.tracking_dir(cur_proj) / f"{cur_wid}.yaml"
                if not candidate.is_file():
                    continue
                child = tracking.load_record(candidate, copy_result=False)
            except Exception:
                continue
            if loaded_records is not None:
                loaded_records[key] = child
        for claim in getattr(child, "resources", ()) or ():
            target = _safe_local_claim_target(claim, cur_proj, local_machine)
            if target is None:
                continue
            next_proj, next_wid = target
            if next_proj != project:
                deps.add(next_proj)
            if (next_proj, next_wid) not in visited:
                queue.append((next_proj, next_wid, local_machine))
    return deps


def _selection_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {field: row[field] for field in _SELECTION_FIELDS if field in row}


def _observe_mux_state(
    records: list[tracking.WorktreeRecord],
    project: str,
    runtime: WorktreesRuntime,
    managed_mux_cache: Any,
    refreshed: set[str],
    *,
    bypass_display_scope: bool = False,
) -> tuple[dict[str, sessions.MuxInfo], bool, set[str]]:
    unobserved_mux_ids: set[str] = set()
    try:
        from . import psmux_observation

        mux_ids = [rec.worktree_id for rec in records]
        mux_ctx = (
            psmux_observation.bypass_sweep_display_scope()
            if refreshed or bypass_display_scope
            else contextlib.nullcontext()
        )
        with mux_ctx:
            raw_mux_map = sessions.mux_status_for_display(mux_ids)
        if records and not any(getattr(info, "observed", True) for info in raw_mux_map.values()):
            mux_map: dict[str, sessions.MuxInfo] = {}
            mux_observed = False
        else:
            mux_map = {
                wid: info for wid, info in raw_mux_map.items()
                if getattr(info, "observed", True)
            }
            unobserved_mux_ids = {
                wid for wid, info in raw_mux_map.items()
                if not getattr(info, "observed", True)
            }
            mux_observed = True
    except MuxObservationUnavailable:
        mux_map = {}
        mux_observed = False
    # Fresh receipt alone cannot qualify cached counts during observation loss.
    if managed_mux_cache is not None and mux_observed:
        from .mux_link import MAPPING_STALE_AFTER_SECONDS

        now = time.time()
        custom_candidates: list[tuple[str, str, int]] = []
        for record in records:
            if record.worktree_id in refreshed or record.worktree_id not in mux_map:
                continue
            entry = managed_mux_cache.get(project, record.worktree_id)
            if entry is not None and not runtime.refreshes.mux_observation_current(
                project, record.worktree_id, entry,
            ):
                continue
            received_at = entry.get("received_at") if entry else None
            mapped_name = entry.get("mux_session") if entry else None
            if (
                not entry or not entry.get("live")
                # A confirmed native observation of wt-<id> takes precedence over cached Manager hints.
                or mapped_name == sessions.mux_session_name(record.worktree_id)
                or isinstance(received_at, bool) or not isinstance(received_at, (int, float))
                or now - received_at > MAPPING_STALE_AFTER_SECONDS
            ):
                continue
            if bypass_display_scope and isinstance(mapped_name, str) and mapped_name:
                custom_candidates.append((record.worktree_id, mapped_name, entry["attached_clients"]))
            else:
                mux_map[record.worktree_id] = sessions.MuxInfo(exists=True, clients=entry["attached_clients"])
        if custom_candidates:
            try:
                live_sessions = sessions._list_mux_sessions(strict=True)
            except MuxObservationUnavailable:
                live_sessions = None
            if live_sessions is None:
                unobserved_mux_ids.update(wid for wid, _, _ in custom_candidates)
            else:
                for wid, mapped_name, _ in custom_candidates:
                    if mapped_name in live_sessions:
                        mux_map[wid] = sessions.MuxInfo(exists=True, clients=live_sessions[mapped_name])
    return mux_map, mux_observed, unobserved_mux_ids


def _apply_pending_refreshes(
    runtime: WorktreesRuntime,
    project: str,
    records: list[tracking.WorktreeRecord],
    managed_mux_cache: Any,
    *,
    cached_selection_rows: dict[str, dict[str, Any]] | None = None,
    stale_selection_ids: set[str] | None = None,
) -> tuple[tuple[tuple[str, dict[str, Any]], ...], set[str]]:
    from . import worktrees_reporting

    pending_refreshes = runtime.refreshes.pending(project)
    if not pending_refreshes:
        return (), set()

    from .list_cli import _refresh_list_record
    from .record_liveness_refresh import _read
    from .worktrees_refresh import record_identity

    read_refreshed: Callable[[Path], tracking.WorktreeRecord] = _read
    positions = {record.worktree_id: index for index, record in enumerate(records)}
    live_select_ids = set(stale_selection_ids or ())
    for _req_id, sel in pending_refreshes:
        if sel.worktree_id:
            live_select_ids.add(sel.worktree_id)
    selection_index = SelectionIndex(
        selection_row(record)
        if cached_selection_rows is None or record.worktree_id in live_select_ids or record.worktree_id not in cached_selection_rows
        else cached_selection_rows[record.worktree_id]
        for record in records
    )
    accepted_requests = []
    refreshed: set[str] = set()
    for request_id, selection in pending_refreshes:
        try:
            selected_ids = selection_index.select(worktrees_reporting.platform_selection(
                selection, detect_platform(),
            ))
        except ProjectionError as error:
            runtime.refreshes.reject(request_id, str(error))
            continue
        except ProjectionUnavailable as error:
            runtime.refreshes.reject(request_id, str(error), code="refresh-unavailable")
            continue
        if len(selected_ids) != 1:
            runtime.refreshes.reject(
                request_id, "Point refresh requires one readable selected record",
                code="refresh-unavailable",
            )
            continue
        record = records[positions[selected_ids[0]]]
        try:
            if record.worktree_id not in refreshed:
                previous_mux = (
                    managed_mux_cache.get(project, record.worktree_id)
                    if managed_mux_cache is not None else None
                )
                with runtime.refreshing_record(
                    record.worktree_path, record_path=record.yaml_path,
                ) as incorporated:
                    updated = _refresh_list_record(record, strict=True)
                    if updated is None:
                        raise ValueError("Selected record disappeared during point refresh")
                    with tracking._RecordLock(updated.yaml_path, require_sidecar=True):
                        persisted = read_refreshed(updated.yaml_path)
                        if any(
                            getattr(persisted, field.name) != getattr(updated, field.name)
                            for field in fields(updated) if field.name != "_reporting_context"
                        ):
                            raise ValueError("Tracking changed after point-refresh verification")
                        incorporated()
                record = updated
                records[positions[record.worktree_id]] = record
                if record.mux_live is False:
                    runtime.refreshes.supersede_mux(project, record.worktree_id, previous_mux)
                refreshed.add(record.worktree_id)
        except (OSError, ValueError, MuxObservationUnavailable, push_timeout.ObservationUnavailable) as error:
            runtime.refreshes.reject(request_id, str(error), code="refresh-unavailable")
            continue
        accepted_requests.append((request_id, record_identity(selection_row(record))))
    return tuple(accepted_requests), refreshed


def _filter_refresh_requests_for_mux(
    runtime: WorktreesRuntime,
    refresh_requests: tuple[tuple[str, dict[str, Any]], ...],
    mux_observed: bool,
    mux_map: dict[str, sessions.MuxInfo],
) -> tuple[tuple[str, dict[str, Any]], ...]:
    if not refresh_requests:
        return ()
    remaining_refreshes = []
    for request_id, selector in refresh_requests:
        target_id = selector.get("worktree_id")
        if not mux_observed or (isinstance(target_id, str) and target_id not in mux_map):
            runtime.refreshes.reject(
                request_id, "Point-refresh publication lacks a current mux observation",
                code="refresh-unavailable",
            )
        else:
            remaining_refreshes.append((request_id, selector))
    return tuple(remaining_refreshes)


def _record_activity_and_claims(
    project: str,
    record: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo | None,
    mux: sessions.MuxInfo | None,
    bridge_live_wts: set[str],
    bare_orphan_wts: set[str],
    *,
    loaded_records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
) -> tuple[bool, frozenset[tuple[str, str]], str | None]:
    from . import worktrees_sweep_tiers

    is_active = (
        (info is not None and info.state == git_ops.WorktreeState.ACTIVE)
        or (mux is not None and mux.exists and mux.clients != 0)
        or record.worktree_id in bridge_live_wts
        or record.worktree_id in bare_orphan_wts
    )
    claims = (
        worktrees_sweep_tiers.collect_transitive_active_claimed_targets(
            project, record, loaded_records=loaded_records,
        )
        if is_active else frozenset()
    )
    content_path = (
        record.worktree_path
        if (
            info is not None and info.state == git_ops.WorktreeState.ACTIVE
            and mux is not None and mux.exists and record.worktree_path
        )
        else None
    )
    return is_active, claims, content_path


def _publish_active_project(
    runtime: WorktreesRuntime, project: str, *,
    observe_records: Callable[[str, list[tracking.WorktreeRecord]], object] | None = None,
    managed_mux_cache: Any = None, on_progress: Callable[[], None] | None = None,
    content_paths: set[str] | None = None,
    publication_guard: Callable[[], contextlib.AbstractContextManager[Any]] | None = None,
    expected_epoch: tuple[str, int] | tuple[str, int, int] | tuple[str, int, int, int] | None = None,
    dep_epochs_snapshot: dict[str, int] | None = None,
    allow_incremental: bool | None = None,
    sweep_mode: str | None = None,
) -> int:
    # The roster is only as fresh as the first fact read for it.
    collected_from = runtime.clock()
    from . import worktrees_refresh

    with worktrees_refresh.project_refresh_scope(runtime.refreshes, project, now=collected_from) as project_refresh_ids:
        with config_cache.cached_load_config_scope():
            tracking_dir = cfg.tracking_dir(project)
            if project_refresh_ids and tracking.list_records is _DEFAULT_LIST_RECORDS:
                try:
                    records = worktrees_refresh.list_records_strict(tracking_dir)
                except Exception as exc:
                    runtime.refreshes.reject_project_many(project_refresh_ids, f"Project-refresh tracking read failed: {exc}")
                    project_refresh_ids.clear()
                    records = tracking.list_records(tracking_dir, copy_records=False)
            else:
                records = (
                    tracking.list_records(tracking_dir, copy_records=False)
                    if tracking.list_records is _DEFAULT_LIST_RECORDS
                    else tracking.list_records(tracking_dir)
                )
            snapshot = runtime.incremental.get(project) if hasattr(runtime, "incremental") else None
            inc_allowed = allow_incremental is not False and sweep_mode != "full" and not project_refresh_ids
            if inc_allowed and snapshot is not None:
                has_targets, targeted_paths, untargeted = worktrees_incremental.changed_targets_for_runtime(runtime, project)
                has_refreshes = bool(runtime.refreshes.pending(project))
                tiered_sweep = sweep_mode in ("active", "background")
                if not untargeted and (has_targets or has_refreshes or tiered_sweep):
                    inc_count = _publish_active_project_incremental(
                        runtime, project, records, snapshot=snapshot, tracking_dir=tracking_dir,
                        targeted_paths=targeted_paths, collected_from=collected_from, observe_records=observe_records,
                        managed_mux_cache=managed_mux_cache, on_progress=on_progress, content_paths=content_paths,
                        publication_guard=publication_guard, expected_epoch=expected_epoch,
                        dep_epochs_snapshot=dep_epochs_snapshot, sweep_mode=sweep_mode,
                    )
                    if inc_count is not None:
                        return inc_count
            return _publish_active_project_records(
                runtime, project, records, collected_from=collected_from, observe_records=observe_records,
                managed_mux_cache=managed_mux_cache, on_progress=on_progress, content_paths=content_paths,
                publication_guard=publication_guard, expected_epoch=expected_epoch,
                dep_epochs_snapshot=dep_epochs_snapshot, project_refresh_ids=project_refresh_ids,
            )


def _publish_active_project_incremental(
    runtime: WorktreesRuntime,
    project: str,
    records: list[tracking.WorktreeRecord],
    *,
    snapshot: worktrees_incremental.ProjectPublishSnapshot,
    tracking_dir: Path,
    targeted_paths: frozenset[str],
    collected_from: float,
    observe_records: Callable[[str, list[tracking.WorktreeRecord]], object] | None = None,
    managed_mux_cache: Any = None,
    on_progress: Callable[[], None] | None = None,
    content_paths: set[str] | None = None,
    publication_guard: Callable[[], contextlib.AbstractContextManager[Any]] | None = None,
    expected_epoch: tuple[str, int] | tuple[str, int, int] | tuple[str, int, int, int] | None = None,
    dep_epochs_snapshot: dict[str, int] | None = None,
    sweep_mode: str | None = None,
) -> int | None:
    from . import __main__ as core

    repo = cfg.load_config(cfg.project_dir(project) / "config.yaml", project=project).default_repo
    current_rev = runtime.store.current_revision(project)
    # Fast pre-check before touching refreshes or mux.
    if (
        snapshot.generation != runtime.store.generation
        or current_rev is None
        or snapshot.revision != current_rev
        or snapshot.wire_platform != runtime.store.wire_platform
        or snapshot.repo_key != worktrees_incremental._repo_key(repo)
    ):
        return None

    if runtime.refreshes.pending(project):
        prelim_by_id = {rec.worktree_id: rec for rec in records}
        stale_selection_ids = (
            (prelim_by_id.keys() - snapshot.records.keys())
            | {
                wid for wid, rec in prelim_by_id.items()
                if wid in snapshot.records and not worktrees_incremental._record_equal(rec, snapshot.records[wid])
            }
        )
        refresh_requests, refreshed = _apply_pending_refreshes(
            runtime, project, records, managed_mux_cache,
            cached_selection_rows=snapshot.selection_rows,
            stale_selection_ids=stale_selection_ids,
        )
    else:
        refresh_requests, refreshed = (), set()
    mux_map, mux_observed, unobserved_mux_ids = _observe_mux_state(
        records, project, runtime, managed_mux_cache, refreshed,
    )
    from . import psmux_observation

    if (mux_age := psmux_observation.last_display_snapshot_age()) is not None:
        collected_from = min(collected_from, runtime.clock() - mux_age)
    from . import worktrees_sweep_tiers

    extra_seeds = worktrees_sweep_tiers.sweep_extra_seeds(
        sweep_mode, project, snapshot, records,
        mux_map=mux_map, unobserved_mux_ids=unobserved_mux_ids,
        external_claimed_ids=runtime.active_claimed_worktrees(project),
    )
    plan = worktrees_incremental.plan_incremental_dirty_set(
        project=project,
        snapshot=snapshot,
        generation=runtime.store.generation,
        current_revision=current_rev,
        wire_platform=runtime.store.wire_platform,
        repo=repo,
        tracking_dir=tracking_dir,
        records=records,
        targeted_paths=targeted_paths,
        point_refresh_ids=refreshed,
        mux_map=mux_map,
        mux_observed=mux_observed,
        unobserved_mux_ids=unobserved_mux_ids,
        extra_seed_ids=extra_seeds,
    )
    if plan is None:
        # Pending refreshes already ran on ``records``; fall back to full without re-running them.
        return _publish_active_project_records(
            runtime, project, records, collected_from=collected_from,
            observe_records=observe_records, managed_mux_cache=managed_mux_cache,
            on_progress=on_progress, content_paths=content_paths,
            publication_guard=publication_guard, expected_epoch=expected_epoch,
            dep_epochs_snapshot=dep_epochs_snapshot,
            pre_refreshed=(refresh_requests, refreshed),
            pre_mux=(mux_map, mux_observed, unobserved_mux_ids),
        )

    if observe_records is not None:
        observe_records(project, records)
    refresh_requests = _filter_refresh_requests_for_mux(runtime, refresh_requests, mux_observed, mux_map)

    dirty_ids = set(plan.dirty_ids)
    records_by_id = plan.records_by_id
    dirty_records = [records_by_id[wid] for wid in sorted(dirty_ids)]

    # Scoped bridge/bare-orphan checks (never sweep all of <session-state> on incremental wakes).
    if reclaim.live_bridge_worktrees is _DEFAULT_LIVE_BRIDGE_WTS:
        (
            bridge_live_wts,
            bridge_live_locks,
            bridge_changed,
            session_state_dir_mtime_ns,
            known_bridge_dirs,
        ) = worktrees_incremental_liveness.targeted_bridge_live_worktrees(
            snapshot, dirty_records, removed_ids=plan.removed_ids,
        )
    else:
        bridge_live_wts = reclaim.live_bridge_worktrees()
        bridge_live_locks = {}
        session_state_dir_mtime_ns = snapshot.session_state_dir_mtime_ns
        known_bridge_dirs = snapshot.known_bridge_dirs
        bridge_changed = (bridge_live_wts ^ set(snapshot.bridge_live_wts)) & records_by_id.keys()

    if reclaim.bare_orphan_worktree_ids is _DEFAULT_BARE_ORPHAN_WTS:
        bare_orphan_wts, bare_orphan_sessions, bare_changed = (
            worktrees_incremental_liveness.targeted_bare_orphan_worktrees(
                snapshot, dirty_records, records_by_id=records_by_id, removed_ids=plan.removed_ids,
            )
        )
    else:
        bare_orphan_wts = reclaim.bare_orphan_worktree_ids()
        bare_orphan_sessions = {}
        bare_changed = (bare_orphan_wts ^ set(snapshot.bare_orphan_wts)) & records_by_id.keys()

    extra_dirty = (bridge_changed | bare_changed) - dirty_ids
    if extra_dirty:
        dirty_ids = worktrees_incremental.expand_dependents(
            project, dirty_ids | extra_dirty, set(plan.removed_ids), records_by_id, snapshot,
            mux_changed_ids=frozenset(extra_dirty),
        )
        dirty_records = [records_by_id[wid] for wid in sorted(dirty_ids)]

    frozen_dirty_ids = frozenset(dirty_ids)
    dirty_session_ctx = sessions.scan_sessions_fast(dirty_records) if dirty_records else sessions.SessionContext()

    inherited_claimed = worktrees_incremental.active_in_project_claimed_targets(
        project, snapshot, exclude_ids=frozen_dirty_ids | plan.removed_ids,
    )
    reuse = display_observation_memo.tiers(
        dirty_records, dirty_session_ctx, mux_map if mux_observed else None,
        bridge_live_wts=bridge_live_wts, bare_orphan_wts=bare_orphan_wts,
        claimed_worktree_ids=runtime.active_claimed_worktrees(project) | inherited_claimed,
        unobserved_mux_ids=unobserved_mux_ids,
    )
    with progress_scope(on_progress), display_observation_memo.display_scope(reuse, fresh=refreshed):
        dirty_state_map = classify_records_for_producer(core, dirty_records, dirty_session_ctx, repo=repo) if dirty_records else {}
    from .downstream_obligations import expand_git_change_ancestors
    frozen_dirty_ids, dirty_records, dirty_session_ctx = expand_git_change_ancestors(
        project, dirty_ids, dirty_records, dirty_state_map, dirty_session_ctx, snapshot, records_by_id,
        plan.removed_ids, sessions.scan_sessions_fast, lambda recs, ctx: classify_records_for_producer(core, recs, ctx, repo=repo),
    )

    descendant_records: dict[tuple[str, str, str], tracking.WorktreeRecord] = {}
    dirty_claim_deps: dict[str, frozenset[str]] = {}
    dirty_active_claims: dict[str, frozenset[tuple[str, str]]] = {}
    dirty_active_ids: set[str] = set()
    dirty_content_paths: dict[str, str] = {}
    for record in dirty_records:
        wid = record.worktree_id
        deps = _collect_transitive_claim_projects(project, (record,), loaded_records=descendant_records)
        if deps:
            dirty_claim_deps[wid] = frozenset(deps)
        is_active, claims, cpath = _record_activity_and_claims(
            project, record, dirty_state_map.get(wid), mux_map.get(wid),
            bridge_live_wts, bare_orphan_wts, loaded_records=descendant_records,
        )
        if is_active:
            dirty_active_ids.add(wid)
        if claims:
            dirty_active_claims[wid] = claims
        if cpath is not None:
            dirty_content_paths[wid] = cpath
            if content_paths is not None:
                content_paths.add(cpath)

    observed_at = time.time()
    seeded_descendants = False

    def serialize(record: tracking.WorktreeRecord, **options: Any) -> dict[str, Any]:
        nonlocal seeded_descendants
        if on_progress is not None:
            on_progress()
        if descendant_records and not seeded_descendants:
            existing_claims = options.get("claim_records")
            if isinstance(existing_claims, dict):
                for key, rec in descendant_records.items():
                    existing_claims.setdefault(key, rec)
                seeded_descendants = True
        return core._worktree_to_dict(record, **options)

    all_claim_records: dict[tuple[str, str, str], tracking.WorktreeRecord] = {
        (rec.execution_machine, rec.repo, rec.worktree_id): rec
        for rec in records
        if hasattr(rec, "machine") and hasattr(rec, "repo")
    }
    if dirty_records:
        with display_observation_memo.display_scope(reuse, fresh=refreshed):
            dirty_rows = materialize(
                dirty_records,
                serialize=serialize if (on_progress is not None or descendant_records) else core._worktree_to_dict,
                observed_at=observed_at,
                state_map=dirty_state_map,
                mux_map=mux_map,
                session_ctx=dirty_session_ctx,
                bare_orphan_wts=bare_orphan_wts,
                bridge_live_wts=bridge_live_wts,
                claim_records=all_claim_records,
                downstream_states=ChainMap(dirty_state_map, snapshot.state_map),
            )
        for row, record in zip(dirty_rows, dirty_records, strict=True):
            if not row.get("title") or row["title"] == "null":
                row["title"] = dirty_session_ctx.latest_summary.get(
                    sessions._normalize_path(record.worktree_path),
                )
        worktrees_incremental.annotate_dirty_delegates(
            dirty_rows, clean_rows=snapshot.rows, excluded_ids=frozen_dirty_ids | plan.removed_ids,
        )
    else:
        dirty_rows = []

    active_claimed: set[tuple[str, str]] = set()
    for wid, clean_claims in snapshot.active_claims_by_id.items():
        if wid not in plan.removed_ids and wid not in frozen_dirty_ids:
            active_claimed.update(clean_claims)
    for dirty_claims in dirty_active_claims.values():
        active_claimed.update(dirty_claims)

    claim_dependencies: set[str] = set()
    for wid, clean_deps in snapshot.claim_deps_by_id.items():
        if wid not in plan.removed_ids and wid not in frozen_dirty_ids:
            claim_dependencies.update(clean_deps)
    for dirty_deps in dirty_claim_deps.values():
        claim_dependencies.update(dirty_deps)

    dependency_epochs = (
        {dep: dep_epochs_snapshot.get(dep, 0) for dep in claim_dependencies}
        if dep_epochs_snapshot is not None and claim_dependencies else None
    )
    dirty_record_heads = {
        record.worktree_id: {
            "creation_nonce": record.creation_nonce,
            "workspace": record.worktree_path,
            "head_session": record.resolved_head_session,
        }
        for record in dirty_records
    }
    all_record_heads = {
        wid: val for wid, val in snapshot.record_heads.items() if wid not in plan.removed_ids
    }
    all_record_heads.update(dirty_record_heads)

    runtime.publish(
        project, dirty_rows, observed_at=observed_at, collected_from=collected_from,
        refresh_requests=refresh_requests,
        publication_guard=publication_guard,
        expected_epoch=expected_epoch,
        active_claimed=active_claimed,
        claim_dependencies=claim_dependencies,
        claim_edges=worktrees_sweep_tiers.cross_project_claim_edges(project, dirty_records, loaded_records=descendant_records),
        claim_edges_replaced_owners=frozen_dirty_ids | plan.removed_ids,
        dependency_epochs=dependency_epochs,
        record_heads=all_record_heads,
        incremental=(plan.removed_ids, snapshot.revision),
    )
    new_rev = runtime.store.current_revision(project)
    if new_rev is not None:
        dirty_selection_rows = {row["id"]: _selection_from_row(row) for row in dirty_rows}
        runtime.incremental.put(
            project,
            worktrees_incremental.update_snapshot(
                snapshot,
                project=project,
                revision=new_rev,
                records_by_id=records_by_id,
                dirty_rows=dirty_rows,
                dirty_selection_rows=dirty_selection_rows,
                dirty_state_map=dirty_state_map,
                mux_map=mux_map,
                unobserved_mux_ids=unobserved_mux_ids,
                bare_orphan_wts=bare_orphan_wts,
                bare_orphan_sessions=bare_orphan_sessions,
                bridge_live_wts=bridge_live_wts,
                bridge_live_locks=bridge_live_locks,
                session_state_dir_mtime_ns=session_state_dir_mtime_ns,
                known_bridge_dirs=known_bridge_dirs,
                dirty_active_claims=dirty_active_claims,
                dirty_claim_deps=dirty_claim_deps,
                dirty_active_ids=dirty_active_ids,
                dirty_content_paths=dirty_content_paths,
                dirty_ids=frozen_dirty_ids,
                removed_ids=plan.removed_ids,
                dirty_record_heads=dirty_record_heads,
                dirty_last_activity={r.worktree_id: v for r in dirty_records if (v := dirty_session_ctx.last_activity.get(sessions._normalize_path(r.worktree_path)))},
            ),
        )
    return len(records)


def _publish_active_project_records(
    runtime: WorktreesRuntime, project: str, records: list[tracking.WorktreeRecord], *,
    collected_from: float, observe_records: Callable[[str, list[tracking.WorktreeRecord]], object] | None = None,
    managed_mux_cache: Any = None, on_progress: Callable[[], None] | None = None,
    content_paths: set[str] | None = None, publication_guard: Callable[[], contextlib.AbstractContextManager[Any]] | None = None,
    expected_epoch: tuple[str, int] | tuple[str, int, int] | tuple[str, int, int, int] | None = None,
    dep_epochs_snapshot: dict[str, int] | None = None,
    pre_refreshed: tuple[tuple[tuple[str, dict[str, Any]], ...], set[str]] | None = None,
    pre_mux: tuple[dict[str, sessions.MuxInfo], bool, set[str]] | None = None,
    project_refresh_ids: list[str] | None = None,
) -> int:
    from . import __main__ as core

    captured_refresh_ids = list(project_refresh_ids) if project_refresh_ids is not None else []
    if observe_records is not None:
        observe_records(project, records)
    refresh_requests, refreshed = (
        pre_refreshed if pre_refreshed is not None
        else _apply_pending_refreshes(runtime, project, records, managed_mux_cache)
    )
    session_ctx = sessions.scan_sessions_fast(records)
    if pre_mux is not None:
        mux_map, mux_observed, unobserved_mux_ids = pre_mux
    else:
        mux_map, mux_observed, unobserved_mux_ids = _observe_mux_state(
            records, project, runtime, managed_mux_cache, refreshed, bypass_display_scope=bool(captured_refresh_ids),
        )
        from . import psmux_observation
        if (mux_age := psmux_observation.last_display_snapshot_age()) is not None:
            collected_from = min(collected_from, runtime.clock() - mux_age)
    refresh_requests = _filter_refresh_requests_for_mux(runtime, refresh_requests, mux_observed, mux_map)
    if captured_refresh_ids and (not mux_observed or unobserved_mux_ids):
        runtime.refreshes.reject_project_many(captured_refresh_ids, "Project-refresh publication lacks complete mux observations")
        captured_refresh_ids.clear()
    liveness_ctx = worktrees_incremental_liveness.fresh_liveness_scope() if captured_refresh_ids else contextlib.nullcontext()
    with liveness_ctx:
        if reclaim.bare_orphan_worktree_ids is _DEFAULT_BARE_ORPHAN_WTS:
            bare_orphan_wts, bare_orphan_sessions = worktrees_incremental_liveness.collect_bare_orphan_observations(records=records)
        else:
            bare_orphan_wts, bare_orphan_sessions = reclaim.bare_orphan_worktree_ids(), {}
        if reclaim.live_bridge_worktrees is _DEFAULT_LIVE_BRIDGE_WTS:
            bridge_live_wts, bridge_live_locks, session_state_dir_mtime_ns, known_bridge_dirs = worktrees_incremental_liveness.collect_bridge_live_observations()
        else:
            bridge_live_wts, bridge_live_locks, session_state_dir_mtime_ns, known_bridge_dirs = reclaim.live_bridge_worktrees(), {}, None, frozenset()
    repo = cfg.load_config(cfg.project_dir(project) / "config.yaml", project=project).default_repo
    # Idle records reuse unchanged display observations; point/project refreshes do not.
    reuse = display_observation_memo.tiers(
        records, session_ctx, mux_map if mux_observed else None, bridge_live_wts=bridge_live_wts,
        bare_orphan_wts=bare_orphan_wts, claimed_worktree_ids=runtime.active_claimed_worktrees(project),
        unobserved_mux_ids=unobserved_mux_ids,
    )
    fresh_display = refreshed | ({r.worktree_id for r in records} if captured_refresh_ids else set())
    with display_observation_memo.display_scope(reuse, fresh=fresh_display):
        with progress_scope(on_progress):
            state_map = classify_records_for_producer(core, records, session_ctx, repo=repo)
        active_claimed: set[tuple[str, str]] = set()
        active_claims_by_id: dict[str, frozenset[tuple[str, str]]] = {}
        claim_deps_by_id: dict[str, frozenset[str]] = {}
        active_worktree_ids: set[str] = set()
        content_path_by_id: dict[str, str] = {}
        descendant_records: dict[tuple[str, str, str], tracking.WorktreeRecord] = {}
        claim_dependencies: set[str] = set()
        for record in records:
            wid = record.worktree_id
            deps = _collect_transitive_claim_projects(project, (record,), loaded_records=descendant_records)
            if deps:
                claim_deps_by_id[wid] = frozenset(deps)
                claim_dependencies.update(deps)
            is_active, claims, cpath = _record_activity_and_claims(
                project, record, state_map.get(wid), mux_map.get(wid),
                bridge_live_wts, bare_orphan_wts, loaded_records=descendant_records,
            )
            if is_active:
                active_worktree_ids.add(wid)
            if claims:
                active_claims_by_id[wid] = claims
                active_claimed.update(claims)
            if cpath is not None:
                content_path_by_id[wid] = cpath
                if content_paths is not None:
                    content_paths.add(cpath)
        observed_at = time.time()

        seeded_descendants = False

        def serialize(record: tracking.WorktreeRecord, **options: Any) -> dict[str, Any]:
            nonlocal seeded_descendants
            if on_progress is not None:
                on_progress()
            if descendant_records and not seeded_descendants:
                existing_claims = options.get("claim_records")
                if isinstance(existing_claims, dict):
                    for key, rec in descendant_records.items():
                        existing_claims.setdefault(key, rec)
                    seeded_descendants = True
            return core._worktree_to_dict(record, **options)

        with config_cache.cached_load_config_scope():
            rows = materialize(
                records,
                serialize=serialize if (on_progress is not None or descendant_records) else core._worktree_to_dict,
                observed_at=observed_at,
                state_map=state_map,
                mux_map=mux_map,
                session_ctx=session_ctx,
                bare_orphan_wts=bare_orphan_wts,
                bridge_live_wts=bridge_live_wts,
            )
    with config_cache.cached_load_config_scope():
        for row, record in zip(rows, records, strict=True):
            if not row.get("title") or row["title"] == "null":
                row["title"] = session_ctx.latest_summary.get(
                    sessions._normalize_path(record.worktree_path),
                )
        from . import delegate_cli

        delegate_cli.annotate_delegate_graph(rows, current_only=True)
        dependency_epochs = (
            {dep: dep_epochs_snapshot.get(dep, 0) for dep in claim_dependencies}
            if dep_epochs_snapshot is not None and claim_dependencies else None
        )
        record_heads = {
            record.worktree_id: {
                "creation_nonce": record.creation_nonce,
                "workspace": record.worktree_path,
                "head_session": record.resolved_head_session,
            }
            for record in records
        }
        from . import worktrees_sweep_tiers

        runtime.publish(
            project, rows, observed_at=observed_at, collected_from=collected_from,
            refresh_requests=refresh_requests, project_refresh_ids=tuple(captured_refresh_ids),
            publication_guard=publication_guard, expected_epoch=expected_epoch,
            active_claimed=active_claimed, claim_dependencies=claim_dependencies,
            claim_edges=worktrees_sweep_tiers.cross_project_claim_edges(project, records, loaded_records=descendant_records),
            dependency_epochs=dependency_epochs, record_heads=record_heads,
        )
        if hasattr(runtime, "incremental"):
            new_rev = runtime.store.current_revision(project)
            if new_rev is not None:
                selection_rows = {row["id"]: _selection_from_row(row) for row in rows}
                runtime.incremental.put(
                    project,
                    worktrees_incremental.build_snapshot(
                        project=project, generation=runtime.store.generation, revision=new_rev,
                        wire_platform=runtime.store.wire_platform, repo=repo, records=records,
                        rows=rows, selection_rows=selection_rows, state_map=state_map,
                        mux_map=mux_map, mux_observed=mux_observed, unobserved_mux_ids=unobserved_mux_ids,
                        bare_orphan_wts=bare_orphan_wts, bare_orphan_sessions=bare_orphan_sessions,
                        bridge_live_wts=bridge_live_wts, bridge_live_locks=bridge_live_locks,
                        session_state_dir_mtime_ns=session_state_dir_mtime_ns,
                        known_bridge_dirs=known_bridge_dirs, active_claims_by_id=active_claims_by_id,
                        claim_deps_by_id=claim_deps_by_id, active_worktree_ids=active_worktree_ids,
                        content_path_by_id=content_path_by_id, record_heads=record_heads,
                        last_activity_by_id={r.worktree_id: v for r in records if (v := session_ctx.last_activity.get(sessions._normalize_path(r.worktree_path)))},
                    ),
                    full=True,
                )
    return len(rows)
