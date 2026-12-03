"""Owner-only enrollment of tracking, git, mux and session roster facts."""

from __future__ import annotations

import contextlib
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import fields
from pathlib import Path
from typing import Any, Protocol, TypeVar

from . import config as cfg
from . import config_cache, display_observation_memo, reclaim, sessions, tracking, push_timeout, git_ops
from .monitor_projection_cache import SegmentOwner
from .observation_progress import progress_scope
from .status_monitor_content import ContentOwner, refresh_content_segments
from machine_transport import detect_platform
from .worktrees_current_rows import materialize, selection_row
from .mux_list_result import MuxObservationUnavailable
from .worktrees_projection_index import ProjectionError, ProjectionUnavailable, SelectionIndex
from .worktrees_runtime import WorktreesRuntime

_T = TypeVar("_T")


class ObservationOwner(SegmentOwner, Protocol):
    def run_observation(
        self, project: str, anchor: str | None, path: str | None, observe: Callable[[], _T],
    ) -> _T: ...


def recheck_publication(governance: Any, lifecycle_priority: Any) -> None:
    from . import __main__ as core

    if lifecycle_priority.is_set():
        raise ProjectionUnavailable("current-roster publication yielded to lifecycle priority")
    core._status_monitor_recheck(governance, "pre-mutation:publish-roster")


def publish_project_rosters(
    projects: Iterable[str], *, interval: float, project_lock: contextlib.AbstractContextManager[Any] | None,
    lifecycle_priority: Any, governance: Any,
    segment_cache: ObservationOwner | None,
    config_cache_for_project: Callable[[str], config_cache.ConfigCacheSession] | None,
    roster_publisher: Callable[[], object] | None, warm_list_cache: Callable[..., object],
) -> None:
    from . import __main__ as core, config_cache

    for project in sorted(projects):
        core._wait_for_lifecycle_priority(lifecycle_priority)
        with cfg.project_scope(project):
            try:
                core._status_monitor_recheck(governance, "pre-mutation:warm-list-cache")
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
            except core._StatusMonitorGovernanceDeferred:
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
) -> int:
    """Publish existing facts, yielding between records when requested."""
    from . import __main__ as core

    project = cfg.project_name()
    epoch = runtime.publication_epoch()
    content_paths: set[str] | None = set() if content_cache is not None else None

    @contextlib.contextmanager
    def commit() -> Iterator[None]:
        with publication_lock if publication_lock is not None else contextlib.nullcontext():
            if publication_recheck is not None:
                publication_recheck()
            yield

    def publish() -> int:
        return _publish_active_project(
            runtime, project, observe_records=observe_records, managed_mux_cache=managed_mux_cache,
            on_progress=on_progress, content_paths=content_paths,
            publication_guard=commit,
            expected_epoch=epoch,
        )

    try:
        if cleanup_owner is not None and git_ops._windows_observation():
            if cleanup_owner.observation_blocked(project):
                raise push_timeout.ObservationCleanupPending("project cleanup pending")
            repo = cfg.load_config(
                cfg.project_dir(project) / "config.yaml", project=project,
            ).default_repo
            count = cleanup_owner.run_observation(project, repo.anchor, None, publish)
        else:
            count = publish()
        # Content observations retain their own TTL and cleanup tickets.
        if content_cache is not None and content_paths is not None:
            refresh_content_segments(
                project, content_paths, content_cache,
                governance_deferred=core._StatusMonitorGovernanceDeferred,
                on_progress=on_progress,
                admitted=content_admitted, before_observation=content_recheck,
            )
        return count
    except Exception as exc:
        runtime.publication_failed(project, exc)
        raise


def _publish_active_project(
    runtime: WorktreesRuntime, project: str, *,
    observe_records: Callable[[str, list[tracking.WorktreeRecord]], object] | None = None,
    managed_mux_cache: Any = None, on_progress: Callable[[], None] | None = None,
    content_paths: set[str] | None = None,
    publication_guard: Callable[[], contextlib.AbstractContextManager[Any]] | None = None,
    expected_epoch: tuple[str, int] | None = None,
) -> int:
    from . import __main__ as core, worktrees_reporting

    # The roster is only as fresh as the first fact read for it.
    collected_from = runtime.clock()
    records = tracking.list_records(cfg.tracking_dir(project))
    if observe_records is not None:
        observe_records(project, records)
    pending_refreshes = runtime.refreshes.pending(project)
    refresh_requests: tuple[tuple[str, dict[str, Any]], ...] = ()
    refreshed = set()
    if pending_refreshes:
        from .list_cli import _refresh_list_record
        from .record_liveness_refresh import _read
        from .worktrees_refresh import record_identity

        read_refreshed: Callable[[Path], tracking.WorktreeRecord] = _read
        positions = {record.worktree_id: index for index, record in enumerate(records)}
        selection_index = SelectionIndex(selection_row(record) for record in records)
        accepted_requests = []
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
        refresh_requests = tuple(accepted_requests)
    session_ctx = sessions.scan_sessions_fast(records)
    try:
        mux_map = sessions.mux_status_many([rec.worktree_id for rec in records])
        mux_observed = True
    except MuxObservationUnavailable:
        mux_map = {}
        mux_observed = False
    if refresh_requests and not mux_observed:
        for request_id, _selector in refresh_requests:
            runtime.refreshes.reject(
                request_id, "Point-refresh publication lacks a current mux observation",
                code="refresh-unavailable",
            )
        refresh_requests = ()
    # Fresh receipt alone cannot qualify cached counts during observation loss.
    if managed_mux_cache is not None and mux_observed:
        from .mux_link import MAPPING_STALE_AFTER_SECONDS

        now = time.time()
        for record in records:
            if record.worktree_id in refreshed:
                continue
            entry = managed_mux_cache.get(project, record.worktree_id)
            if entry is not None and not runtime.refreshes.mux_observation_current(
                project, record.worktree_id, entry,
            ):
                continue
            received_at = entry.get("received_at") if entry else None
            if (
                not entry or not entry.get("live")
                or isinstance(received_at, bool) or not isinstance(received_at, (int, float))
                or now - received_at > MAPPING_STALE_AFTER_SECONDS
            ):
                continue
            mux_map[record.worktree_id] = sessions.MuxInfo(
                exists=True, clients=entry["attached_clients"],
            )
    repo = cfg.load_config(cfg.project_dir(project) / "config.yaml", project=project).default_repo
    # Idle records reuse unchanged display observations; point refreshes do not.
    reuse = display_observation_memo.tiers(records, session_ctx, mux_map if mux_observed else None)
    with progress_scope(on_progress), display_observation_memo.display_scope(reuse, fresh=refreshed):
        state_map = core._classify_records_live(records, session_ctx, repo=repo)
    if content_paths is not None:
        for record in records:
            info = state_map.get(record.worktree_id)
            mux = mux_map.get(record.worktree_id)
            if (
                info is not None and info.state == git_ops.WorktreeState.ACTIVE
                and mux is not None and mux.exists and record.worktree_path
            ):
                content_paths.add(record.worktree_path)
    bare_orphan_wts = reclaim.bare_orphan_worktree_ids()
    bridge_live_wts = reclaim.live_bridge_worktrees()
    observed_at = time.time()

    def serialize(record: tracking.WorktreeRecord, **options: Any) -> dict[str, Any]:
        if on_progress is not None:
            on_progress()
        result: dict[str, Any] = core._worktree_to_dict(record, **options)
        return result

    with config_cache.cached_load_config_scope():
        with display_observation_memo.display_scope(reuse, fresh=refreshed):
            rows = materialize(
                records,
                serialize=serialize if on_progress is not None else core._worktree_to_dict,
                observed_at=observed_at,
                state_map=state_map,
                mux_map=mux_map,
                session_ctx=session_ctx,
                bare_orphan_wts=bare_orphan_wts,
                bridge_live_wts=bridge_live_wts,
            )
        for row, record in zip(rows, records, strict=True):
            if not row.get("title") or row["title"] == "null":
                row["title"] = session_ctx.latest_summary.get(
                    sessions._normalize_path(record.worktree_path),
                )
        from . import delegate_cli

        delegate_cli.annotate_delegate_graph(rows, current_only=True)
        runtime.publish(
            project, rows, observed_at=observed_at, collected_from=collected_from,
            refresh_requests=refresh_requests,
            publication_guard=publication_guard,
            expected_epoch=expected_epoch,
            record_heads={
                record.worktree_id: {
                    "creation_nonce": record.creation_nonce,
                    "workspace": record.worktree_path,
                    "head_session": record.resolved_head_session,
                }
                for record in records
            },
        )
    return len(rows)
