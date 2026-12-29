"""Worktree discovery endpoints -- /api/v1/worktrees.

Lists worktrees across all configured agents by running
``<project> list --json`` locally or via SSH; cached in-memory and
refreshed periodically.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
import contextvars
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ..agent_registry import AgentConfig, AgentResolver
from ..loop_governance import LoopGovernance
from ..models import SessionInfo, WorktreeHandoffRequest
from ..session_manager import (
    DaemonDrainingError,
    SessionManager,
)
from .transcript_cache import coalescer_for_app as _transcript_coalescer_for_app
from .worktree_binstub import resolve_local_binstub as _resolve_local_binstub
from .worktree_entry import WorktreeEntry as _WorktreeEntry
from .worktree_entry import observe_worktree_list as _observe_worktree_list
from .worktree_entry import parse_worktree_list as _parse_worktree_list  # noqa: F401 -- compatibility export
from .worktree_project_refresh import (
    current_roster_generation, failed_command_error_text,
    is_project_refresh_unsupported, is_unacknowledged_current_roster,
    project_refresh_suppressed, run_project_refresh_source,
)
from .worktree_refresh import (
    FRESH_SECONDS, MAX_CRAWL_CONCURRENCY, WORKTREE_TIMEOUT_SENTINEL,
    DiscoveryReadError, WorktreeRefreshOwner, is_option_unsupported, worktree_sources,
)
from .worktree_refresh import is_classify_unsupported as _is_classify_unsupported
from .worktree_probe import (
    find_worktree_entry as _find_cached_worktree_entry,  # noqa: F401 -- native resume shares this owner boundary
    owning_agent as _owning_agent,
    probe_archived_owner as _probe_archived_owner,
    probe_live_worktree as _probe_live_worktree,
    resolve_already_live as _resolve_already_live,  # noqa: F401 -- native resume shares this liveness boundary
)

log = logging.getLogger("agent-bridge")

router = APIRouter(tags=["worktrees"])

_CMD_TIMEOUT = 30.0
# Phase-5 (worktree-finality-and-obligations): a longer budget for a
# `--classify` crawl -- the extra ~5 git calls per worktree can exceed
# _CMD_TIMEOUT on a large/slow target. Mirrors the Picker's own 60s budget.
_CLASSIFY_CMD_TIMEOUT = 60.0
_GOVERNANCE_BACKOFF_SECONDS = 10.0

#: Per-worktree locks serializing the fresh-start spawn (#1683) so two
#: concurrent resumes can't each create a second owned controller in a
#: worktree the SessionManager doesn't hard-guard (local/SSH targets).
_fresh_start_locks: dict[str, asyncio.Lock] = {}

#: Per-crawl fan-out limiter so multi-source discovery stays bounded without
#: changing ``_crawl_agent``'s call signature for existing monkeypatches.
_CRAWL_SEMAPHORE: contextvars.ContextVar[asyncio.Semaphore | None] = contextvars.ContextVar(
    "agent_bridge_worktree_crawl_semaphore", default=None,
)
#: Per-crawl map recording each source's post-semaphore read-start timestamp
#: without altering ``_crawl_agent``'s call signature.
_CRAWL_READ_ORDER: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "agent_bridge_worktree_crawl_read_order", default=None,
)


class WorktreeDiscoveryCache:
    """In-memory cache for discovered worktrees.

    When *interval* > 0, a background task refreshes the cache
    periodically. When 0 (the default), it's populated on-demand via
    :meth:`crawl_if_empty`.
    """

    def __init__(
        self, interval: float = 0, *, max_crawl_concurrency: int = MAX_CRAWL_CONCURRENCY,
    ) -> None:
        if max_crawl_concurrency < 1:
            raise ValueError("max_crawl_concurrency must be >= 1")
        self._cache: dict[str, list[_WorktreeEntry]] = {}
        self._interval = interval
        self._max_crawl_concurrency = max_crawl_concurrency
        self._task: asyncio.Task[None] | None = None
        self._resolver: AgentResolver | None = None
        self._refresh = WorktreeRefreshOwner()
        self._governance: LoopGovernance | None = None
        self._owner_thread: threading.Thread | None = None
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        # Python 3.10 has no Task.cancelling(); track cancellation
        # requests ourselves so worktree_runtime.capture_worktrees() can
        # detect an in-progress cancel without that 3.11-only API.
        self._cancel_requested = False
        # worktree-finality-and-obligations (Phase 5): the classify-backfill
        # tasks crawl_if_empty() spawns must obey the same daemon lifecycle as
        # the periodic loop -- retained here so stop() can cancel/await them
        # instead of leaving a live _exec_ex subprocess mutating the cache
        # during the remainder of application shutdown.
        self._backfill_tasks: set[asyncio.Task[None]] = set()
        # Phase-5 follow-up (review): an agent whose remote agent-worktrees
        # rejects --classify stays that way for the life of the process (it
        # doesn't get upgraded without a redeploy) -- cache the verdict per
        # agent so a long-lived bridge daemon doesn't repeat a failed
        # classify probe on every periodic sweep. Mirrors the Picker's own
        # per-source `use_classify` caching (picker_tui.data_ssh).
        self._classify_unsupported: set[str] = set()
        self._fresh_unsupported: set[str] = set()
        self._passive_unsupported: set[str] = set()
        self._project_refresh_sources: set[str] = set()
        self._project_refresh_unsupported: dict[str, tuple[str | None, float]] = {}
        # Coalesce concurrent same-id archived probes onto one in-flight
        # task instead of an N-agent stampede per call.
        self._archive_probe_inflight: dict[
            str, asyncio.Task[tuple[str, AgentConfig] | None]
        ] = {}
        # Coalesce concurrent same-id live-existence probes (#6744) onto one
        # in-flight task, same rationale as ``_archive_probe_inflight`` above
        # but returning the full entry (needed for the worktree's on-disk
        # path), and not restricted to archived records.
        self._live_probe_inflight: dict[
            str, asyncio.Task["tuple[str, _WorktreeEntry] | None"]
        ] = {}

    def configure(self, *, interval: float) -> None:
        """Update the discovery interval (must be called before start)."""
        self._interval = interval

    def start(
        self,
        resolver: AgentResolver,
        *,
        governance: LoopGovernance | None = None,
    ) -> None:
        """Start periodic discovery in the background (if interval > 0)."""
        if self._refresh.closed:
            if self._refresh.pending:
                raise RuntimeError("Worktree discovery still owns a shutdown refresh")
            self._refresh = WorktreeRefreshOwner()
            self._cache = {}
        self._sync_sources(resolver)
        self._resolver = resolver
        self._governance = governance
        self._owner_thread = threading.current_thread()
        self._owner_loop = asyncio.get_running_loop()
        if self._interval > 0:
            self._cancel_requested = False
            self._task = asyncio.create_task(
                self._loop(resolver), name="worktree-discovery",
            )
            log.info(
                "Worktree periodic discovery enabled (interval=%.0fs)",
                self._interval,
            )
        else:
            # A completed (possibly cancelled) task from a prior
            # periodic run must not linger: capture_worktrees() refuses
            # any retained completed task regardless of the cancel flag.
            self._task = None
            self._cancel_requested = False
            log.info("Worktree periodic discovery disabled (on-demand only)")

    async def stop(self) -> None:
        await self._refresh.close()
        if self._task and not self._task.done():
            self._cancel_requested = True
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        # Cancel scheduling/joining wrappers, not the refresh they observe.
        # Exact-ID probes retain their existing cancellation policy.
        for pending in (
            [t for t in self._backfill_tasks if not t.done()],
            [t for t in self._archive_probe_inflight.values() if not t.done()],
            [t for t in self._live_probe_inflight.values() if not t.done()],
        ):
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Worktree background task raised during shutdown")

    def get_all(self) -> dict[str, list[_WorktreeEntry]]:
        return dict(self._cache)

    def _sync_sources(self, resolver: AgentResolver | None) -> None:
        prev_epoch = self._refresh.epoch
        self._cache = self._refresh.sync_sources(
            resolver, self._cache, self._classify_unsupported, self._fresh_unsupported,
            self._passive_unsupported, self._project_refresh_sources,
        )
        if self._refresh.epoch != prev_epoch:
            kept = set(self._refresh.sources)
            self._project_refresh_unsupported = {k: v for k, v in self._project_refresh_unsupported.items() if k in kept}

    def render_snapshot(self) -> dict[str, Any]:
        self._sync_sources(self._resolver)
        if self._refresh.needs_refresh(max_age=max(30.0, self._interval)):
            self._ensure_warm()
        return self._refresh.metadata(max_age=max(30.0, self._interval))

    def warm_if_stale(self) -> None:
        """Start the owned background refresh for an expired or failed source.

        A non-empty cache is never recrawled by ``crawl_if_empty`` and
        periodic discovery is off by default, so ordinary listings use this to
        recover stale sources without waiting for the refresh.
        """
        if self._resolver is not None:
            self.render_snapshot()

    def warm_local_if_stale(
        self, names: Collection[str], *, transport_free: bool = False,
    ) -> asyncio.Task[None] | None:
        """Start a single-flight local-only background refresh without touching remotes."""
        resolver = self._resolver
        if resolver is None or not names:
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._sync_sources(resolver)
        if not self._refresh.needs_local_refresh(names, max_age=FRESH_SECONDS):
            return None
        scoped = frozenset(names)
        return self._refresh.ensure_local(
            lambda epoch: self._do_crawl(
                resolver, classify=False, epoch=epoch, only_sources=scoped,
                **({"transport_free": True} if transport_free else {}),
            ),
            scope=scoped,
        )

    def _ensure_warm(self) -> asyncio.Task[None] | None:
        resolver = self._resolver
        if resolver is None:
            return None
        return self._refresh.warm(
            lambda epoch: self._do_crawl(resolver, classify=False, epoch=epoch),
            lambda: self._backfill_classify(resolver), self._backfill_tasks,
        )

    async def refresh_live(self) -> dict[str, Any]:
        self._sync_sources(self._resolver)
        task = self._refresh.ensure(
            lambda epoch: self._do_crawl(self._resolver, classify=True, fresh=True, epoch=epoch),
            live=True,
        )
        return await self._refresh.wait(task)

    async def probe_archived(
        self, worktree_id: str, resolver: AgentResolver,
    ) -> tuple[str, AgentConfig] | None:
        """Single-flight archived-record probe: coalesces concurrent callers
        for the same ``worktree_id`` onto one in-flight task, shielded from
        a cancelled caller.
        """
        task = self._archive_probe_inflight.get(worktree_id)
        if task is None:
            task = asyncio.create_task(_probe_archived_owner(worktree_id, resolver))
            self._archive_probe_inflight[worktree_id] = task

            def _evict(t: asyncio.Task[tuple[str, AgentConfig] | None], wid: str = worktree_id) -> None:
                if self._archive_probe_inflight.get(wid) is t:
                    del self._archive_probe_inflight[wid]

            task.add_done_callback(_evict)
        # Shield: a cancelled caller must never cancel the shared task out
        # from under other concurrent callers; eviction is done-callback-only.
        return await asyncio.shield(task)

    async def probe_live(
        self, worktree_id: str, resolver: AgentResolver,
    ) -> tuple[str, "_WorktreeEntry"] | None:
        """Single-flight live-existence probe (#6744): coalesces concurrent
        callers for the same ``worktree_id`` onto one in-flight task, same
        rationale as :meth:`probe_archived` but returning the full entry
        (needed for the worktree's on-disk path) and not restricted to
        archived records -- covers a fresh, uncached, still-active worktree
        too. Used as the fallback when the fleet-wide crawl cache doesn't
        (yet) know about this worktree, so the cache never gates existence.
        """
        task = self._live_probe_inflight.get(worktree_id)
        if task is None:
            task = asyncio.create_task(_probe_live_worktree(worktree_id, resolver))
            self._live_probe_inflight[worktree_id] = task

            def _evict(t: asyncio.Task[tuple[str, _WorktreeEntry] | None], wid: str = worktree_id) -> None:
                if self._live_probe_inflight.get(wid) is t:
                    del self._live_probe_inflight[wid]

            task.add_done_callback(_evict)
        return await asyncio.shield(task)

    async def crawl_if_empty(self) -> None:
        """Trigger a crawl only if the cache has no data yet.

        Legacy cold requests wait for the fast, unclassified first pass.
        Both it and its classify backfill use the retained refresh owner;
        abandoning this wait cannot cancel a source's work.
        """
        if self._cache or not self._resolver:
            return
        self._sync_sources(self._resolver)
        task = self._ensure_warm()
        if task is None:
            return
        await asyncio.shield(task)

    async def _backfill_classify(self, resolver: AgentResolver) -> None:
        """Fire-and-forget classify backfill after the fast first paint.

        Best-effort: any failure just leaves the cache at its unclassified
        (no ``closure``) state until the next successful crawl.
        """
        try:
            if self._refresh.pending or self._refresh.closed:
                return
            await self.crawl(resolver)
        except Exception:
            log.exception("Worktree classify backfill failed")

    async def crawl(self, resolver: AgentResolver) -> None:
        """Join the retained discovery holder, shielded from caller cancellation."""
        self._sync_sources(resolver)
        task = self._refresh.ensure(
            lambda epoch: self._do_crawl(resolver, classify=True, epoch=epoch),
        )
        if task is not None:
            await asyncio.shield(task)

    async def _do_crawl(
        self, resolver: AgentResolver | None, *, epoch: int,
        classify: bool = True, fresh: bool = False,
        only_sources: Collection[str] | None = None,
        transport_free: bool = False,
    ) -> None:
        """Crawl all eligible agents concurrently (the actual work).

        Only the refresh owner starts this operation. Publication is atomic
        and fenced against source replacement or shutdown.
        """
        if not fresh:
            # Yield one loop turn without calling asyncio.sleep so caller-triggered
            # warm_if_stale()/render_snapshot() HTTP responses flush immediately
            # without disturbing sleep-monkeypatching tests.
            loop = asyncio.get_running_loop()
            turn: asyncio.Future[None] = loop.create_future()

            def _complete_turn() -> None:
                if not turn.done():
                    turn.set_result(None)

            loop.call_soon(_complete_turn)
            await turn
        self._sync_sources(self._resolver if self._resolver is not None else resolver)
        if resolver is None or not self._refresh.current(epoch):
            return
        eligible = [
            (name, cfg) for name, cfg in worktree_sources(resolver).items()
            if cfg.project and cfg.worktree_discovery
            and (only_sources is None or name in only_sources)
        ]
        if only_sources is not None and not eligible:
            return
        inventory_only_names = getattr(resolver, "inventory_sources", None) or {}
        from .worktree_inventory import _CRAWL_SELECTION

        selection_token = None
        if any(name in inventory_only_names and not cfg.host for name, cfg in eligible):
            from ..session_lifecycle_cli import (
                _agent_worktrees_environment, _agent_worktrees_launch_prefix,
            )

            try:
                resolved_prefix = await asyncio.to_thread(
                    _agent_worktrees_launch_prefix, allow_path_fallback=False,
                )
                shared_env = (
                    await asyncio.to_thread(_agent_worktrees_environment)
                    if resolved_prefix else None
                )
                selection_token = _CRAWL_SELECTION.set((
                    tuple(resolved_prefix) if resolved_prefix else (),
                    shared_env,
                ))
            except (OSError, ValueError, RuntimeError):
                selection_token = _CRAWL_SELECTION.set(((), None))
        read_order: dict[str, int] = {}
        semaphore_token = _CRAWL_SEMAPHORE.set(asyncio.Semaphore(self._max_crawl_concurrency))
        order_token = _CRAWL_READ_ORDER.set(read_order)
        try:
            results = await asyncio.gather(
                *(self._crawl_agent(
                    name, cfg, resolver, epoch=epoch, classify=classify,
                    **({"fresh": True} if fresh else {}),
                    **({"transport_free": True} if transport_free else {}),
                )
                  for name, cfg in eligible),
                return_exceptions=True,
            )
        finally:
            _CRAWL_READ_ORDER.reset(order_token)
            _CRAWL_SEMAPHORE.reset(semaphore_token)
            if selection_token is not None:
                _CRAWL_SELECTION.reset(selection_token)
        governance = self._governance.recheck("pre-mutation:update-worktree-cache") if self._governance else None
        if governance is not None and governance.get("status") != "ready":
            raise RuntimeError(
                "worktree discovery governance changed before cache update: "
                f"{governance.get('reason')}"
            )

        self._sync_sources(self._resolver if self._resolver is not None else resolver)
        if not self._refresh.current(epoch):
            return
        self._cache = self._refresh.update_results(
            epoch, self._cache, [name for name, _ in eligible], results,
            read_order=read_order,
        )

    async def _crawl_agent(
        self,
        agent_name: str,
        config: AgentConfig,
        resolver: AgentResolver,
        *,
        epoch: int | None = None,
        classify: bool = True,
        fresh: bool = False,
        transport_free: bool = False,
    ) -> list[_WorktreeEntry]:
        """List worktrees for a single agent via subprocess or SSH.

        ``classify=False`` skips ``--classify`` entirely (a single legacy
        call bounded by ``_CMD_TIMEOUT``) -- used for the fast, blocking
        first-paint crawl so a synchronous caller is never exposed to the
        longer classify budget.
        """
        project = config.project
        if epoch is None:
            epoch = self._refresh.epoch
        if not project:
            return []
        inventory_only = agent_name in (getattr(resolver, "inventory_sources", None) or {})
        if fresh and not inventory_only and agent_name in self._fresh_unsupported:
            if (order := _CRAWL_READ_ORDER.get()) is not None:
                order[agent_name] = self._refresh.next_read_order()
            raise DiscoveryReadError("source-refresh-unsupported")

        is_local = (
            is_native_local_source(config, resolver) if transport_free else not config.host
        )
        if transport_free and not is_local:
            if (order := _CRAWL_READ_ORDER.get()) is not None:
                order[agent_name] = self._refresh.next_read_order()
            raise DiscoveryReadError("source-unavailable")
        host: str | None = None
        user: str | None = None
        if not is_local:
            # SSH -- resolve through topology for correct alias/user
            try:
                target = resolver.resolve(agent_name)
            except (KeyError, ValueError) as exc:
                if (order := _CRAWL_READ_ORDER.get()) is not None:
                    order[agent_name] = self._refresh.next_read_order()
                log.warning("Cannot resolve agent %s for discovery: %s", agent_name, exc)
                raise DiscoveryReadError("source-unavailable") from exc
            # If the resolved target is the local machine, run locally
            # instead of SSH (avoids loopback SSH failures)
            if _is_local_target(target.host, resolver, target.execution_space_key):
                is_local = True
            else:
                host = target.host or config.host
                user = target.user or config.ssh_user

        read_started = time.monotonic()
        timed_out = False
        native_success = False
        cancelled = False

        async def _run(args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
            nonlocal read_started, timed_out
            read_started = time.monotonic()
            if is_local:
                if inventory_only:
                    from .worktree_inventory import (
                        WINDOWS_CLEANUP_UNCONFIRMED, WINDOWS_READ_BUSY, read,
                    )

                    raw_out, err = await read(
                        project, args,
                        timeout=_CMD_TIMEOUT if timeout is None else timeout,
                    )
                    if raw_out is None and err in (WINDOWS_CLEANUP_UNCONFIRMED, WINDOWS_READ_BUSY):
                        raise DiscoveryReadError(err)
                else:
                    raw_out, err = await _run_local_ex(project, args, timeout=timeout)
            else:
                raw_out, err = await _run_ssh_ex(
                    host=host, user=user, project=project, args=args,
                    timeout=timeout,
                )
            if raw_out is None and err == WORKTREE_TIMEOUT_SENTINEL:
                timed_out = True
            return raw_out, err

        async def _fallback_passive(*, timeout: float | None = None) -> str | None:
            if fresh or inventory_only or agent_name in self._passive_unsupported:
                return None
            if timeout is not None and timeout <= 0:
                return None
            passive_raw, passive_stderr = await _run(["list", "--json", "--passive"], timeout=timeout)
            if passive_raw is None and is_option_unsupported(passive_stderr, "--passive"):
                if self._refresh.current(epoch):
                    self._passive_unsupported.add(agent_name)
            return passive_raw

        def _canonicalize_local(raw_text: str, entries: list[_WorktreeEntry]) -> list[_WorktreeEntry]:
            if not is_local or not entries:
                return entries
            from ..bridge_observations import canonical_local_machine_for_context

            canonical = canonical_local_machine_for_context(raw_text, resolver)
            if canonical is not None:
                for item in entries:
                    if item.machine != canonical:
                        item.machine = canonical
            return entries

        async def _run_project_refresh(observed_gen: str | None = None) -> list[_WorktreeEntry]:
            nonlocal native_success
            def _mark_unsupported() -> None:
                if self._refresh.current(epoch):
                    self._project_refresh_sources.discard(agent_name); self._project_refresh_unsupported[agent_name] = (observed_gen, time.monotonic())
            def _mark_supported() -> None:
                if self._refresh.current(epoch):
                    self._project_refresh_unsupported.pop(agent_name, None); self._project_refresh_sources.add(agent_name)
            proj_raw, observed = await run_project_refresh_source(
                _run, lambda text: _observe_worktree_list(text, agent_name, fresh=True, read_started=read_started, retain=True),
                timeout=_CLASSIFY_CMD_TIMEOUT, on_unsupported=_mark_unsupported, on_supported=_mark_supported,
                is_unsupported=lambda text: is_project_refresh_unsupported(text, is_option_unsupported=is_option_unsupported),
                error_cls=DiscoveryReadError,
            )
            _canonicalize_local(proj_raw, observed)
            native_success = getattr(observed, "diagnostic", None) is None
            return observed

        async def _observe_list(raw_text: str, *, source_fresh: bool, passive_fb: bool) -> list[_WorktreeEntry]:
            nonlocal native_success
            try:
                observed = _observe_worktree_list(raw_text, agent_name, fresh=source_fresh, read_started=read_started, retain=True)
            except DiscoveryReadError as err:
                retry_project = str(err) == "source-refresh-unsupported" or (
                    str(err) in {"source-stale", "source-degraded", "source-incomplete"} and is_unacknowledged_current_roster(raw_text)
                )
                observed_gen = current_roster_generation(raw_text) if retry_project else None
                if source_fresh and retry_project and not project_refresh_suppressed(self._project_refresh_unsupported, agent_name, observed_gen):
                    return await _run_project_refresh(observed_gen)
                raise
            _canonicalize_local(raw_text, observed)
            native_success = observed.diagnostic is None and not passive_fb
            return observed

        async def _execute() -> list[_WorktreeEntry]:
            used_passive_fallback = False
            source_fresh = fresh and not inventory_only
            if source_fresh and agent_name in self._project_refresh_sources:
                return await _run_project_refresh()
            legacy_args = ["list", "--json", "--passive"] if inventory_only else ["list", "--json", "--mux-details", *(["--fresh"] if source_fresh else [])]
            if not classify or inventory_only or agent_name in self._classify_unsupported:
                first_paint_deadline = time.monotonic() + _CMD_TIMEOUT
                raw, stderr = await _run(legacy_args)
                if raw is None:
                    if source_fresh and is_option_unsupported(stderr, "--fresh"):
                        if self._refresh.current(epoch):
                            self._fresh_unsupported.add(agent_name)
                        raise DiscoveryReadError("source-refresh-unsupported")
                    raw = await _fallback_passive(timeout=None if classify else first_paint_deadline - time.monotonic())
                    if raw is None:
                        raise DiscoveryReadError("source-read-failed")
                    used_passive_fallback = True
                return await _observe_list(raw, source_fresh=source_fresh, passive_fb=used_passive_fallback)

            raw, stderr = await _run([*legacy_args, "--classify"], timeout=_CLASSIFY_CMD_TIMEOUT)
            if raw is None:
                if source_fresh and is_option_unsupported(stderr, "--fresh"):
                    if self._refresh.current(epoch):
                        self._fresh_unsupported.add(agent_name)
                    raise DiscoveryReadError("source-refresh-unsupported")
                if stderr and _is_classify_unsupported(stderr):
                    log.info("agent %s: --classify unsupported by remote agent-worktrees; falling back to unclassified list", agent_name)
                    if self._refresh.current(epoch):
                        self._classify_unsupported.add(agent_name)
                elif source_fresh and timed_out:
                    raise DiscoveryReadError("source-read-failed")
                else:
                    log.warning("agent %s: classified worktree list failed/timed out; falling back to unclassified list", agent_name)
                raw, stderr = await _run(legacy_args)

            if raw is None:
                if source_fresh and is_option_unsupported(stderr, "--fresh"):
                    if self._refresh.current(epoch):
                        self._fresh_unsupported.add(agent_name)
                    raise DiscoveryReadError("source-refresh-unsupported")
                raw = await _fallback_passive()
                if raw is None:
                    raise DiscoveryReadError("source-read-failed")
                used_passive_fallback = True

            return await _observe_list(raw, source_fresh=source_fresh, passive_fb=used_passive_fallback)

        async def _admit_and_execute() -> list[_WorktreeEntry]:
            nonlocal timed_out, cancelled
            if (order := _CRAWL_READ_ORDER.get()) is not None:
                order[agent_name] = self._refresh.next_read_order()
            if not self._refresh.admit_source(agent_name, epoch=epoch):
                raise DiscoveryReadError("source-circuit-open")
            with self._refresh.hold_source(agent_name):
                try:
                    return await _execute()
                except (TimeoutError, asyncio.TimeoutError, subprocess.TimeoutExpired):
                    timed_out = True
                    raise
                except asyncio.CancelledError:
                    cancelled = True
                    self._refresh.cancel_source_probe(agent_name, epoch=epoch)
                    raise
                finally:
                    if not cancelled:
                        self._refresh.complete_source(
                            agent_name, epoch=epoch, timed_out=timed_out, native_success=native_success,
                        )

        current_at_entry = self._refresh.current(epoch)
        semaphore = _CRAWL_SEMAPHORE.get()
        while True:
            if semaphore is not None:
                await semaphore.acquire()
            try:
                if self._refresh.closed or (current_at_entry and not self._refresh.current(epoch)):
                    raise DiscoveryReadError("source-superseded")
                holder = self._refresh.source_holder(agent_name)
                if holder is None:
                    return await _admit_and_execute()
                if self._refresh.current(epoch) and self._refresh.source_suppressed(agent_name):
                    raise DiscoveryReadError("source-circuit-open")
            finally:
                if semaphore is not None:
                    semaphore.release()
            # A queued crawl reserves neither the source nor a fan-out permit.
            await asyncio.shield(holder)
            if not self._refresh.current(epoch):
                raise DiscoveryReadError("source-superseded")

    async def _loop(self, resolver: AgentResolver) -> None:
        first_pass = True
        while True:
            if not first_pass:
                await asyncio.sleep(self._interval)
            result = self._governance.recheck("iteration-boundary:worktree-discovery") if self._governance else None
            if result is not None and result.get("status") != "ready":
                log.warning(
                    "Periodic worktree discovery backing off at %s: %s (%s)",
                    result.get("checkpoint"),
                    result.get("reason"),
                    result.get("status"),
                )
                await asyncio.sleep(_GOVERNANCE_BACKOFF_SECONDS)
                continue
            try:
                await self.crawl(resolver)
                if first_pass:
                    log.info("Worktree discovery started -- %d agents", len(self._cache))
            except Exception:
                log.exception("Periodic worktree discovery failed")
            first_pass = False


# -- Subprocess helpers -------------------------------------------------------


async def _run_local(
    project: str, args: list[str] | None = None, *, timeout: float | None = None,
) -> str | None:
    """Run ``<project> <args>`` locally (defaults to ``list --json``)."""
    stdout, _stderr = await _run_local_ex(project, args, timeout=timeout)
    return stdout


async def _run_local_ex(
    project: str, args: list[str] | None = None, *, timeout: float | None = None,
) -> tuple[str | None, str]:
    """Like :func:`_run_local`, also returning stderr (empty on success) so
    a caller can distinguish a timeout/crash from a rejected flag."""
    binstub_str = await asyncio.to_thread(_resolve_local_binstub, project)
    cmd = [binstub_str, *(args if args is not None else ["list", "--json"])]
    return await _exec_ex(cmd, timeout=timeout)


def _is_local_target(
    ssh_host: str | None, resolver: AgentResolver, execution_space_key: str | None = None,
) -> bool:
    """Use the resolver's selected identity for transport loopback."""
    return resolver.is_local_transport(ssh_host, execution_space_key=execution_space_key)


def is_native_local_source(config: AgentConfig, resolver: AgentResolver) -> bool:
    """Classify a static worktree source without preparing a spawn target."""
    return not config.provider and (
        not config.host
        or (not config.spawn_command and resolver._is_local_loopback_agent(config))
    )


async def _run_ssh(
    host: str, user: str | None, project: str, args: list[str] | None = None,
    *, timeout: float | None = None, ssh_shell: str | None = None,
) -> str | None:
    """Run ``<project> <args>`` on a remote machine via SSH."""
    stdout, _stderr = await _run_ssh_ex(
        host=host, user=user, project=project, args=args, timeout=timeout,
        **({"ssh_shell": ssh_shell} if ssh_shell is not None else {}),
    )
    return stdout


async def _run_ssh_ex(
    host: str | None, user: str | None, project: str,
    args: list[str] | None = None, *, timeout: float | None = None, ssh_shell: str | None = None,
) -> tuple[str | None, str]:
    """Run the profile and return stdout/stderr.

    The legacy ``user`` keyword stays accepted for caller compatibility but
    never overrides the SSH profile's login user.
    """
    if not host:
        raise ValueError("SSH target requires a host (SSH alias)")
    from ..worktree_owner_operation import owner_ssh_command

    remote_cmd = owner_ssh_command(
        project, args if args is not None else ["list", "--json"], ssh_shell,
    )

    cmd = [
        "ssh",
        "-o", "ConnectTimeout=10",
        "-o", "BatchMode=yes",
        "-T",
        host,
        remote_cmd,
    ]
    return await _exec_ex(cmd, timeout=timeout)


async def _exec(cmd: list[str], *, timeout: float | None = None) -> str | None:
    """Execute a command and return stdout, or None on failure."""
    stdout, _stderr = await _exec_ex(cmd, timeout=timeout)
    return stdout


async def _exec_ex(
    cmd: list[str], *, timeout: float | None = None,
) -> tuple[str | None, str]:
    """Like :func:`_exec`, also returning stderr (empty string on success
    or when unavailable) so a caller can distinguish a timeout/crash from
    a rejected flag."""
    from ._worktree_exec_cleanup import spawn_exec_process

    proc: asyncio.subprocess.Process | None = None
    job: Any = None
    eff_timeout = _CMD_TIMEOUT if timeout is None else timeout
    try:
        proc, job = await spawn_exec_process(cmd)
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=eff_timeout,
        )
        stderr_text = stderr.decode(errors="replace")
        if proc.returncode != 0:
            err_detail = failed_command_error_text(stdout, stderr_text)
            log.error("Command failed (rc=%d): %s\nstderr: %s", proc.returncode, " ".join(cmd), err_detail[:500])
            return None, err_detail
        return stdout.decode(), stderr_text
    except (TimeoutError, asyncio.TimeoutError):
        log.error("Command timed out after %.0fs: %s", eff_timeout, " ".join(cmd))
        if job is not None:
            job.close()
            job = None
        _kill_process_tree(proc)
        if proc:
            try:
                await asyncio.wait_for(proc.communicate(), timeout=5)
            except Exception:
                pass
        return None, WORKTREE_TIMEOUT_SENTINEL
    except asyncio.CancelledError:
        if job is not None:
            job.close()
            job = None
        if proc and proc.returncode is None:
            _kill_process_tree(proc)
            try:
                await asyncio.wait_for(proc.communicate(), timeout=5)
            except Exception:
                pass
        raise
    except Exception:
        log.exception("Failed to run: %s", " ".join(cmd))
        return None, ""
    finally:
        if job is not None:
            job.close()


def _kill_process_tree(proc: asyncio.subprocess.Process | None) -> None:
    """Terminate the child *and its owned subtree* so no grandchild (e.g. a
    venv worker or mux probe) orphans on timeout (#4439). Uses process-group
    SIGKILL on POSIX and identity-bound leaf-first termination on Windows.
    Never raises.
    """
    if proc is None or proc.returncode is not None:
        return
    pid = proc.pid
    if sys.platform != "win32" and hasattr(os, "killpg") and hasattr(os, "getpgid"):
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass  # group unavailable -- fall through to a direct child kill
    if sys.platform == "win32":
        from ._worktree_exec_cleanup import kill_windows_process_tree

        kill_windows_process_tree(pid)
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


# -- Singleton cache (initialized via app lifespan) ---------------------------

_discovery_cache = WorktreeDiscoveryCache()


def get_cache() -> WorktreeDiscoveryCache:
    return _discovery_cache


def cache_for_app(app: FastAPI) -> WorktreeDiscoveryCache:
    """Use the lifespan's retained cache, with legacy lookup for detached apps."""
    if hasattr(app.state, "worktree_discovery_cache"):
        cache = app.state.worktree_discovery_cache
        if not isinstance(cache, WorktreeDiscoveryCache):
            raise RuntimeError("Application worktree cache ownership is invalid")
        return cache
    return get_cache()


# -- Route handlers -----------------------------------------------------------


@router.get("/api/v1/worktrees")
async def list_worktrees(
    request: Request,
    render: bool = Query(False),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    """List discovered worktrees across all agents, grouped by agent name.

    Returns all worktrees reported by each machine's binstub.  Worktrees
    that have been deleted from disk are not returned (the binstub only
    reports what physically exists).

    Each worktree prefers a live qualified bridge record over an inactive
    predecessor, retaining recency within each class, so consumers can load
    history, resume, or detect a session that is still live:

    - ``session_id``: latest bridge session for this worktree, or None
    - ``acp_session_id``: that session's ACP-sourced id (durable identity),
      or None
    - ``durable_session_id``: the identifier to persist or deep-link with --
      ``acp_session_id`` when known, else the (non-durable) bridge
      ``session_id``
    - ``session_status``: that session's status (idle/running/stopped/...)
    - ``session_turn_count``: number of prompt turns on that session
    - ``session_live``: True if the session is currently running or idle
      with a live process (attached/active, not stopped or ended)

    Each worktree also carries interactive-mux (``wt-<id>`` tmux/psmux)
    liveness on its owning machine -- the *second ownership* a consumer must
    respect (a live picker-launched Copilot CLI, distinct from a bridge ACP
    session, #1883):

    - ``mux_session``: True if a ``wt-<id>`` mux session exists on the machine
    - ``mux_clients``: attached terminal count (None if unknown)
    - ``mux_attached``: whether a terminal is attached (None if unknown)
    - ``interactive_cli``: ``held`` (attached/unknown), ``at-rest``
      (detached but running), or ``none`` -- so a consumer can render a
      do-not-disturb badge and route to take-over instead of a blind connect

    ``render=true`` opts into prompt cache-only rendering with warming/stale
    evidence. Unversioned cold requests retain the blocking first crawl.
    ``refresh=true`` joins one owned refresh for at most ten wall seconds;
    expiry never releases or cancels that holder.
    """
    cache = cache_for_app(request.app)
    refresh_result = None
    if refresh:
        refresh_result = await cache.refresh_live()
    elif not render:
        await cache.crawl_if_empty()
        cache.warm_if_stale()
    metadata = cache.render_snapshot() if render and not refresh else cache._refresh.metadata()
    groups = cache.get_all()

    sessions_by_wt: dict[str, list[Any]] = {}
    mgr = getattr(request.app.state, "session_manager", None)
    resolver = getattr(request.app.state, "resolver", None)
    from ..local_session_catalog import REPOSITORY_INVENTORY_UNAVAILABLE

    if getattr(resolver, "repository_inventory_unavailable", False):
        metadata = {
            **metadata, "completeness": "incomplete",
            "repository_inventory": {
                "availability": "unavailable", "reason": REPOSITORY_INVENTORY_UNAVAILABLE,
            },
        }
    deferred = getattr(request.app.state, "deferred_cold_start", None)
    if deferred is not None and not deferred.loaded:  # passive start before it owns sessions
        metadata = {
            **metadata, "completeness": "incomplete",
            "bridge_sessions": {"availability": "unavailable", "reason": "sessions_not_loaded"},
        }
    elif mgr is not None:
        for session in mgr.list_sessions():
            wt_id = getattr(session.target, "worktree_id", None)
            if wt_id:
                sessions_by_wt.setdefault(wt_id, []).append(session)

    from ..workspace_transport_identity import identity as transport_identity

    owner_targets: dict[str, tuple[str, str | None] | None] = {}

    def _decorate(owner: str, wt: _WorktreeEntry) -> dict[str, Any]:
        entry = wt.to_dict()
        config = getattr(resolver, "agents", {}).get(owner)
        candidates = [
            candidate for candidate in sessions_by_wt.get(wt.id, [])
            if config is not None and isinstance(config.project, str)
            and candidate.agent_name == owner
            and candidate.target.project == config.project and candidate.target.cwd == wt.path
        ]
        candidates.sort(
            key=lambda candidate: candidate.status.value in {"created", "starting", "running", "idle"},
            reverse=True,
        )
        if resolver is not None and candidates and owner not in owner_targets:
            owner_targets[owner] = transport_identity(resolver, owner)
        expected = owner_targets.get(owner)
        session = next((
            candidate for candidate in candidates
            if expected is not None
            and (candidate.target.type, candidate.target.host) == expected
        ), None)
        if session is not None:
            public_status, at_rest, _liveness = session.public_state()
            status = public_status.value
            entry["session_id"] = session.session_id
            entry["acp_session_id"] = session.acp_session_id
            entry["durable_session_id"] = session.acp_session_id or session.session_id
            entry["session_status"] = status
            entry["session_at_rest"] = at_rest
            entry["session_turn_count"] = session.turn_count
            entry["session_live"] = status in ("running", "idle")
        else:
            entry["session_id"] = None
            entry["acp_session_id"] = None
            entry["durable_session_id"] = None
            entry["session_status"] = None
            entry["session_at_rest"] = False
            entry["session_turn_count"] = 0
            entry["session_live"] = False
        return entry

    return {
        "groups": {
            name: [_decorate(name, wt) for wt in worktrees]
            for name, worktrees in groups.items()
        },
        "discovery": metadata,
        **({"refresh": refresh_result} if refresh_result is not None else {}),
    }

def _latest_session_for_worktree(mgr: Any, worktree_id: str) -> Any:
    """Return the most-recently-updated bridge session for a worktree, or None."""
    if mgr is None:
        return None
    for session in mgr.list_sessions():  # sorted newest-first
        if getattr(session.target, "worktree_id", None) == worktree_id:
            return session
    return None


@router.post("/api/v1/worktrees/{worktree_id}/resume", response_model=SessionInfo)
async def resume_worktree(
    worktree_id: str, request: Request, reclaim: bool = False, strict: bool = False
) -> SessionInfo | JSONResponse:
    """Keep the original HTTP shape while always preserving the native head."""
    from ..worktree_native_resume import resume_native_worktree

    return await resume_native_worktree(worktree_id, request, "acp", reclaim=reclaim, strict=strict)


@router.post("/api/v1/worktrees/{worktree_id}/handoff", response_model=SessionInfo)
async def handoff_worktree(
    worktree_id: str, request: Request, reason: str | None = None, seed: bool = True
) -> SessionInfo:
    """Hand a worktree's current session off to a fresh successor in place.

    Worktree-level convenience verb: a UI consumer that only knows the
    worktree handle (no session id, no ``/new``/``/clear`` affordance) can
    request an in-place changeover. Resolves the worktree's current
    session and hands it off; the returned successor becomes the
    worktree's new current session.

    Errors: 404 (no session), 409 (single-checkout agent or mid-turn), 502
    (successor failed to spawn -- predecessor retained), 503 (draining).
    """
    from .sessions import _session_info

    mgr = getattr(request.app.state, "session_manager", None)
    session = _latest_session_for_worktree(mgr, worktree_id)
    if mgr is None or session is None:
        raise HTTPException(
            status_code=404,
            detail=f"No session found for worktree {worktree_id}",
        )
    try:
        successor = await mgr.handoff_session(
            session.session_id, reason=reason, seed=seed
        )
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"Session {session.session_id} not found"
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return _session_info(successor, mgr)


@router.post(
    "/api/v1/worktrees/{worktree_id}/handoff-request",
    response_model=SessionInfo,
)
async def handoff_worktree_request(
    worktree_id: str,
    handoff: WorktreeHandoffRequest,
    request: Request,
) -> SessionInfo:
    """Perform an externally-seeded in-place handoff for a worktree session.

    This is the control-plane seam used by ``context-handoff``'s best-effort
    `agent-bridge handoff-request` ping from some OTHER extension-enabled
    session. The caller already composed the durable baton, so it supplies
    the exact successor opening turn (``seed_text``) plus the session it
    believes currently owns the worktree. Resolves the worktree's current
    bridge session, verifies it still matches, and reuses
    ``SessionManager.handoff_session`` with the external seed.

    Additive only: agent-bridge's own ACP-hosted sessions don't rely on it,
    remaining fully self-contained under ``SessionManager``'s internal
    context-pressure + self-authored-brief flow.

    Errors: 404 (no current session, or requested session no longer
    matches), 409 (single-checkout agent or mid-turn), 502 (successor
    failed to spawn), 503 (draining).
    """
    from .sessions import _session_info

    mgr = getattr(request.app.state, "session_manager", None)
    session = _latest_session_for_worktree(mgr, worktree_id)
    if mgr is None or session is None:
        raise HTTPException(
            status_code=404,
            detail=f"No session found for worktree {worktree_id}",
        )
    requested = mgr.get_session(handoff.session_id) if mgr is not None else None
    if (
        requested is None
        or getattr(requested.target, "worktree_id", None) != worktree_id
        or requested.session_id != session.session_id
    ):
        raise HTTPException(
            status_code=404,
            detail=(
                f"No current session found for worktree {worktree_id} "
                f"matching {handoff.session_id}"
            ),
        )
    try:
        successor = await mgr.handoff_session(
            session.session_id,
            reason="context-handoff-request",
            seed_text=handoff.seed_text,
            handoff_token=handoff.handoff_token,
        )
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Session {session.session_id} not found",
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return _session_info(successor, mgr)


# -- Session reading (worktree-scoped) ----------------------------------------


async def _run_for_agent_ex(
    agent_name: str,
    config: AgentConfig,
    resolver: AgentResolver,
    args: list[str],
) -> tuple[str | None, str]:
    """Like :func:`_run_for_agent`, also returning stderr for option-support checks."""
    if not config.project:
        return None, ""
    if not config.host:
        return await _run_local_ex(config.project, args)
    try:
        target = resolver.resolve(agent_name)
    except (KeyError, ValueError) as exc:
        log.warning("Cannot resolve agent %s for session read: %s", agent_name, exc)
        return None, str(exc)
    if _is_local_target(target.host, resolver, target.execution_space_key):
        return await _run_local_ex(config.project, args)
    if target.ssh_shell in {"pwsh", "powershell", "cmd"}:
        return await _run_ssh_ex(
            host=target.host or config.host, user=target.user or config.ssh_user,
            project=config.project, args=args, ssh_shell=target.ssh_shell,
        )
    return await _run_ssh_ex(
        host=target.host or config.host,
        user=target.user or config.ssh_user,
        project=config.project,
        args=args,
    )


async def _run_for_agent(
    agent_name: str,
    config: AgentConfig,
    resolver: AgentResolver,
    args: list[str],
) -> str | None:
    """Run ``<project> <args>`` on the host that owns ``agent_name``."""
    stdout, _stderr = await _run_for_agent_ex(agent_name, config, resolver, args)
    return stdout


@router.get("/api/v1/worktrees/{worktree_id}/sessions")
async def list_worktree_sessions(
    worktree_id: str, request: Request,
) -> dict[str, Any]:
    """List the CLI sessions belonging to a worktree.

    Shells to ``<project> list-sessions --worktree <id> --json`` on the
    owning machine -- the authoritative, branch-independent session
    registry maintained by agent-worktrees (counts sessions launched by
    the picker *and* by agent-bridge / Mission Control).

    For the worktree's full head-succession/fork-lineage graph, see
    ``GET /api/v1/worktrees/{id}/lineage`` instead.
    """
    cache = cache_for_app(request.app)
    await cache.crawl_if_empty()

    owner = await _owning_agent(worktree_id, request)
    if owner is None:
        raise HTTPException(
            status_code=404,
            detail=f"Worktree {worktree_id} not found on any agent",
        )
    agent_name, config = owner
    resolver = request.app.state.resolver

    raw = await _run_for_agent(
        agent_name, config, resolver,
        ["list-sessions", "--worktree", worktree_id, "--json"],
    )
    if raw is None:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to read sessions for worktree {worktree_id}",
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Invalid session JSON for worktree {worktree_id}",
        ) from exc

    sessions = data.get("sessions", data) if isinstance(data, dict) else data
    # session-lifecycle: forward the ground-layer's asserted head so a consumer
    # (Neuron Forge) resolves the current session head-first (derive-dont-
    # duplicate -- the bridge keeps no head of its own).
    head_session = data.get("head_session") if isinstance(data, dict) else None
    return {
        "worktree_id": worktree_id,
        "agent_name": agent_name,
        "head_session": head_session if isinstance(head_session, str) else None,
        "sessions": sessions if isinstance(sessions, list) else [],
    }


@router.get("/api/v1/worktrees/{worktree_id}/lineage")
async def get_worktree_lineage(
    worktree_id: str, request: Request,
) -> dict[str, Any]:
    """Return a worktree's authoritative, bounded session/handoff/controller
    lineage graph -- the current head, every session with its
    predecessor/successor, the head-transition history, and the handoff
    ledger (each entry carries its own ``state``, so a caller can tell a
    genuine **fork** from ordinary resolved/cancelled history). Shells out
    to ``<project> worktree-lineage --worktree <id> --json`` on the
    machine that owns the worktree.
    """
    cache = cache_for_app(request.app)
    await cache.crawl_if_empty()

    owner = await _owning_agent(worktree_id, request)
    if owner is None:
        raise HTTPException(
            status_code=404,
            detail=f"Worktree {worktree_id} not found on any agent",
        )
    agent_name, config = owner
    resolver = request.app.state.resolver

    raw = await _run_for_agent(
        agent_name, config, resolver,
        ["worktree-lineage", "--worktree", worktree_id, "--json"],
    )
    if raw is None:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to read lineage for worktree {worktree_id}",
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Invalid lineage JSON for worktree {worktree_id}",
        ) from exc
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=502,
            detail=f"Invalid lineage JSON for worktree {worktree_id}",
        )
    return {"agent_name": agent_name, **data}


@router.get("/api/v1/worktrees/{worktree_id}/sessions/{session_id}/transcript")
async def get_worktree_session_transcript(
    worktree_id: str,
    session_id: str,
    request: Request,
    tail: int | None = Query(default=None, ge=1, le=5000),
) -> dict[str, Any]:
    """Return the rendered transcript for a session in a worktree.

    Shells out to ``<project> session-transcript <session_id> --json`` on
    the machine that owns the worktree, so a consumer can view a CLI
    transcript for *any* session in *any* worktree. When ``tail`` is given,
    passes ``--tail <N>`` to read from EOF (falling back to an unbounded
    read plus slice for older remote binaries) and short-TTL caches the
    bounded response; concurrent requests always coalesce into a single
    subprocess invocation.

    Falls through to a registered cold-store provider when there is no
    live owning agent, or the owning agent's local session-state has
    nothing for this session (mirrors ``get_session``'s bare-lookup
    fallback).
    """
    cache = cache_for_app(request.app)
    await cache.crawl_if_empty()

    async def _load() -> dict[str, Any]:
        owner = await _owning_agent(worktree_id, request)
        agent_name: str | None = None
        events: list[Any] = []
        meta: dict[str, Any] | None = None

        if owner is not None:
            agent_name, config = owner
            resolver = request.app.state.resolver
            if tail is not None:
                raw, stderr = await _run_for_agent_ex(
                    agent_name, config, resolver,
                    ["session-transcript", session_id, "--tail", str(tail), "--json"],
                )
                if raw is None and is_option_unsupported(stderr, "--tail"):
                    raw = await _run_for_agent(
                        agent_name, config, resolver,
                        ["session-transcript", session_id, "--json"],
                    )
            else:
                raw = await _run_for_agent(
                    agent_name, config, resolver,
                    ["session-transcript", session_id, "--json"],
                )
            if raw is None:
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to read transcript for session {session_id}",
                )
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Invalid transcript JSON for session {session_id}",
                ) from exc
            events = data.get("events", []) if isinstance(data, dict) else []
            if tail is not None and len(events) > tail:
                events = events[-tail:]
            meta = data.get("meta") if isinstance(data, dict) else None

        if not events:
            mgr: SessionManager = request.app.state.session_manager
            cold = await mgr.fetch_cold_store_session(session_id)
            if cold is not None and (
                cold.worktree_id is None or cold.worktree_id == worktree_id
            ):
                events = list(cold.events[-tail:] if tail is not None else cold.events)
                meta = {
                    "read_only": True,
                    "at_rest": True,
                    "worktree_id": cold.worktree_id,
                }
            elif owner is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Worktree {worktree_id} not found on any agent",
                )

        return {
            "worktree_id": worktree_id,
            "agent_name": agent_name,
            "session_id": session_id,
            "events": events,
            "meta": meta,
        }

    coalescer = _transcript_coalescer_for_app(request.app)
    return await coalescer.get_or_fetch(
        (worktree_id, session_id, tail),
        _load,
        cacheable=tail is not None,
    )


@router.post("/api/v1/worktrees/{worktree_id}/restart")
async def restart_worktree_copilot(
    worktree_id: str, request: Request, force: bool = False,
    expected_holder: str | None = None,
) -> dict[str, Any]:
    """Restart a worktree's interactive (mux-launched) Copilot in place.
    Shells to ``<project> restart <id> --json`` on the owning machine:
    graceful double Ctrl-C then a hard mux ``kill-session`` fallback,
    keeping the worktree **on disk** for a later relaunch/ACP-resume.
    ``force=true`` skips the graceful quit. ``expected_holder``, when given,
    fences the invalidate-on-take-over below to that live-session id (#2906
    race hardening; see ``db.expire_live_sessions_for_worktree``). Returns
    ``{worktree_id, had_session, method, ok}`` (``method``: none | graceful |
    hard | failed).
    """
    cache = cache_for_app(request.app)
    await cache.crawl_if_empty()

    owner = await _owning_agent(worktree_id, request)
    if owner is None:
        raise HTTPException(
            status_code=404,
            detail=f"Worktree {worktree_id} not found on any agent",
        )
    agent_name, config = owner
    resolver = request.app.state.resolver

    args = ["restart", worktree_id, "--json"]
    if force:
        args.append("--no-graceful")

    raw = await _run_for_agent(agent_name, config, resolver, args)
    if raw is None:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to restart Copilot for worktree {worktree_id}",
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Invalid restart JSON for worktree {worktree_id}",
        ) from exc

    method = data.get("method", "unknown")
    ok = bool(data.get("ok", False))
    had_session = bool(data.get("had_session", False))

    # Invalidate-on-take-over (#2906): demote the live registration (fenced
    # to expected_holder), only when had_session -- a no-op is never proof
    # a bare claimant was terminated.
    if ok and had_session:
        db = getattr(request.app.state, "db", None)
        if db is not None:
            try:
                n = db.expire_live_sessions_for_worktree(
                    worktree_id, now=time.time(), expected_session_id=expected_holder
                )
                if n:
                    log.info(
                        "restart_worktree %s: expired %d live registration(s)",
                        worktree_id, n,
                    )
            except Exception:
                # CLI stopped, but its registration may still be 'live' --
                # report failure so a caller never forces past that row.
                log.warning("restart_worktree %s: invalidation failed", worktree_id, exc_info=True)
                ok = False

    return {
        "worktree_id": data.get("worktree_id", worktree_id),
        "agent_name": agent_name,
        "had_session": had_session,
        "method": method,
        "ok": ok,
    }
