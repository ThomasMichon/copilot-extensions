"""agent-bridge daemon startup/shutdown wiring for the Phase 3b agent-roster
background cache -- split out of ``app.py`` to stay within its module-size
cap (pivot-streaming-transport Phase 3b, mirroring Phase 3a's own
``client_events.py`` extraction for the same reason).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .agent_registry_cache import AgentRosterCache
    from .agent_registry_discovery import DiscoveryResult

log = logging.getLogger("agent-bridge")

_NAMESPACE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_DIAGNOSTIC_NAMESPACES = 8


class RosterWarmupError(RuntimeError):
    """Fail-closed initial roster warm-up error carrying a bounded diagnostic."""

    def __init__(
        self,
        message: str,
        *,
        readiness_error: str,
        reason: str,
        namespaces: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.readiness_error = readiness_error
        self.reason = reason
        self.namespaces = namespaces


def _bound_namespaces(raw: Iterable[object]) -> tuple[list[str], int]:
    cleaned = sorted({
        item
        for item in raw
        if isinstance(item, str) and _NAMESPACE_TOKEN_RE.fullmatch(item) is not None
    })
    return cleaned[:_MAX_DIAGNOSTIC_NAMESPACES], len(cleaned)


def _format_namespaces(names: list[str], total: int) -> str:
    shown = ", ".join(names)
    overflow = total - len(names)
    return f"{shown} (+{overflow} more)" if overflow > 0 else shown


def _uninitialized_namespaces(roster_cache: Any) -> list[str]:
    entries = getattr(roster_cache, "_entries", None)
    if not isinstance(entries, dict):
        return []
    return sorted(
        ns
        for ns, entry in entries.items()
        if isinstance(ns, str)
        and getattr(getattr(entry, "state", None), "value", getattr(entry, "state", None))
        == "uninitialized"
    )


def _describe_warmup_stall(
    roster_cache: Any, stalled_namespaces: list[str],
) -> tuple[str, list[str], str]:
    """Classify an initial warm-up timeout into a bounded reason and namespaces."""
    if not getattr(roster_cache, "discovery_ever_ok", False):
        last: DiscoveryResult | None = getattr(roster_cache, "last_discovery_result", None)
        if last is None:
            if getattr(roster_cache, "discovery_in_flight", False):
                return (
                    "discovery_in_flight",
                    [],
                    "provider discovery scan did not finish within 30s",
                )
            return (
                "discovery_not_completed",
                [],
                "provider discovery never completed within 30s",
            )
        if last.raised:
            return (
                "discovery_raised",
                [],
                "provider discovery raised an exception",
            )
        if last.failed_namespaces:
            names, total = _bound_namespaces(last.failed_namespaces)
            if names:
                return (
                    "discovery_failed_namespaces",
                    names,
                    f"provider discovery failed for namespace(s): {_format_namespaces(names, total)}",
                )
            return (
                "discovery_failed_namespaces",
                [],
                "provider discovery failed for one or more namespaces",
            )
        if last.indeterminate:
            names, total = _bound_namespaces(last.indeterminate_namespaces)
            if names:
                return (
                    "discovery_indeterminate",
                    names,
                    f"provider discovery remained indeterminate for namespace(s): {_format_namespaces(names, total)}",
                )
            return (
                "discovery_indeterminate",
                [],
                "provider discovery remained indeterminate",
            )
        if last.superseded:
            return (
                "discovery_superseded",
                [],
                "provider discovery was superseded before applying",
            )
        return (
            "discovery_incomplete",
            [],
            "provider discovery did not complete cleanly",
        )

    names, total = _bound_namespaces(stalled_namespaces)
    if names:
        return (
            "namespace_warmup_timeout",
            names,
            f"stalled namespace(s): {_format_namespaces(names, total)} (scan did not finish within 30s)",
        )
    return (
        "namespace_warmup_timeout",
        [],
        "namespace scan(s) did not finish within 30s",
    )


class _RosterHosting:
    """Keep the cache's original discovery operations beyond cancelled joiners."""

    def __init__(self, cache: AgentRosterCache) -> None:
        self.cache = cache
        self.discoveries: set[asyncio.Task[None]] = set()
        self.stopping: asyncio.Task[None] | None = None
        prior = cache._discovery_task
        self.unknown_discovery = (
            cache._discovery_generation > 1
            or (prior is None and cache._discovery_started_at is not None)
        )
        if self.unknown_discovery:
            log.warning("Late roster attachment lacks discovery history; retaining unknown completion")
        if prior is not None:
            if (
                not prior.done()
                and inspect.getcoroutinestate(
                    prior.get_coro(),  # type: ignore[arg-type]
                ) == inspect.CORO_CREATED
            ):
                prior.cancel()
                self._retain(prior, lambda: False)
            else:
                self._retain(prior, lambda: True)
                if not prior.done():
                    async def join_prior() -> None:
                        await asyncio.shield(prior)

                    cache._discovery_task = asyncio.create_task(join_prior())
        original = cache._do_scan_discovery

        async def discover(generation: int) -> None:
            dispatched = False

            async def operation() -> None:
                nonlocal dispatched
                if cache._stopping or generation != cache._discovery_generation:
                    return
                dispatched = True
                await original(generation)

            owner = asyncio.create_task(operation())
            self._retain(owner, lambda: dispatched)
            return await asyncio.shield(owner)

        cache._do_scan_discovery = discover  # type: ignore[method-assign]

    def _retain(
        self, owner: asyncio.Task[None], dispatched: Callable[[], bool],
    ) -> None:
        self.discoveries.add(owner)

        def completed(task: asyncio.Task[None]) -> None:
            if task.cancelled() and dispatched():
                log.warning("Discovery owner cancelled; retaining unknown native completion")
                return
            self.discoveries.discard(task)
            if not task.cancelled():
                task.exception()

        owner.add_done_callback(completed)

    async def _stop(self) -> None:
        # Retained native results must still pass the cache's original token
        # check; a stopped generation must never publish a belated report.
        if not self.cache._stopping:
            self.cache._discovery_generation += 1
        await self.cache.stop()

    async def stop(self, *, settle: bool) -> None:
        if self.stopping is None:
            self.stopping = asyncio.create_task(self._stop())
        cancellation: asyncio.CancelledError | None = None
        failure: Exception | None = None
        while True:
            try:
                await asyncio.shield(self.stopping)
                break
            except asyncio.CancelledError as error:
                cancellation = error
                if self.stopping.cancelled():
                    self.stopping = asyncio.create_task(self._stop())
            except Exception as error:
                failure = error
                break
        if settle:
            while self.pending:
                try:
                    await asyncio.sleep(.02)
                except asyncio.CancelledError as error:
                    cancellation = error
        if cancellation is not None:
            raise cancellation
        if failure is not None:
            raise failure

    @property
    def pending(self) -> bool:
        native = self.cache._provider_work
        return (
            self.unknown_discovery
            or any(task.cancelled() or not task.done() for task in self.discoveries)
            or any(not task.done() for task in self.cache._owned_scans)
            or any(not task.done() for task in native.reads)
            or any(not future.done() for future in native.samples)
        )


async def start_agent_roster_cache(app: Any, resolver: Any, cfg: Any) -> None:
    """Start the Phase 3b agent-roster cache for ``resolver`` and block
    until it warms up -- gates readiness so a zero-downtime cutover never
    promotes a generation whose cache hasn't completed its own first scan.
    A bounded wait: a genuinely unreachable namespace provider must not
    block readiness forever (its entry stays FAILED, never silently OK).
    A no-op for a test double that isn't a real ``AgentResolver`` -- it
    doesn't implement the namespace-resolver surface the cache needs and
    never has any namespaces to cache in the first place.

    Idempotent against ``_initialize_readiness()``'s own background-retry
    loop: a prior attempt's cache (if any) is stopped first, so a retried
    initialization never leaks a duplicate, still-scanning background loop
    that shutdown could then only ever stop the newest of.
    """
    from .agent_registry import AgentResolver
    from .agent_registry_cache import AgentRosterCache

    if not isinstance(resolver, AgentResolver):
        return
    await stop_agent_roster_cache(app, settle=False)
    roster_cache = AgentRosterCache(
        resolver, refresh_interval=cfg.agent_roster_cache_interval,
        idle_refresh_interval=getattr(cfg, "agent_roster_cache_idle_interval", None),
    )
    roster_cache._hosting_custody = _RosterHosting(roster_cache)
    app.state.agent_roster_cache = roster_cache
    roster_cache.start()
    warmed = await roster_cache.wait_until_warm(timeout=30.0)
    if not warmed:
        stalled_before = _uninitialized_namespaces(roster_cache)
        reason, stalled_names, detail = _describe_warmup_stall(
            roster_cache, stalled_before,
        )
        log.warning(
            "Agent roster cache did not finish warming up within 30s "
            "(reason=%s, namespaces=%s: %s) -- force-failing any "
            "still-uninitialized namespace so readiness never promotes "
            "with one left in a genuinely unknown state",
            reason,
            ",".join(stalled_names) if stalled_names else "none",
            detail,
        )
        await roster_cache.force_fail_uninitialized_namespaces()
        if not roster_cache.discovery_ever_ok:
            # Discovery itself never completed a single clean pass within
            # the warm-up bound (e.g. a hung initial scan) -- `_entries`
            # can still be empty at this point, so the force-fail above
            # had nothing to act on and `wait_until_warm`'s own check
            # vacuously passed over zero known namespaces. Readiness must
            # never publish for a roster that was never actually scanned
            # at all -- raising here (rather than silently returning)
            # routes through `_initialize_readiness()`'s own existing
            # retry/backoff loop, the same recovery path any other
            # startup failure already takes (it stops this cache and
            # starts a fresh one on the next attempt).
            final_reason, final_names, final_detail = _describe_warmup_stall(
                roster_cache, stalled_before,
            )
            raise RosterWarmupError(
                "agent roster cache: discovery never completed a clean "
                f"pass within the warm-up timeout ({final_detail}) -- "
                "refusing to publish readiness with an unscanned roster",
                readiness_error=(
                    f"initialization failed: agent roster warm-up "
                    f"({final_reason}: {final_detail})"
                ),
                reason=final_reason,
                namespaces=tuple(final_names),
            )


async def stop_agent_roster_cache(app: Any, *, settle: bool = True) -> None:
    roster_cache = getattr(app.state, "agent_roster_cache", None)
    if roster_cache is not None:
        custody = getattr(roster_cache, "_hosting_custody", None)
        if custody is None:
            custody = roster_cache._hosting_custody = _RosterHosting(roster_cache)
        retiring: list[_RosterHosting] | None = getattr(
            app.state, "retiring_agent_rosters", None,
        )
        if retiring is None:
            retiring = app.state.retiring_agent_rosters = []
        if custody not in retiring:
            retiring.append(custody)
    retired: list[_RosterHosting] = getattr(app.state, "retiring_agent_rosters", [])
    cancellation: asyncio.CancelledError | None = None
    failure: Exception | None = None
    try:
        for custody in tuple(retired):
            try:
                await custody.stop(settle=settle)
            except asyncio.CancelledError as error:
                cancellation = error
            except Exception as error:
                failure = error
    finally:
        retired[:] = [custody for custody in retired if custody.pending]
    if cancellation is not None:
        raise cancellation
    if failure is not None:
        raise failure
