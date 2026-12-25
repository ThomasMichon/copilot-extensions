"""Publish local inventory coverage on the spoke's existing cadence."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from typing import TYPE_CHECKING, Any

from fastapi import Request

from .federation_freshness import (
    MAX_VALIDITY_S,
    SNAPSHOT_SOURCES,
    CoveragePublication,
    CoverageSource,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .federation_spoke_client import FederationSpokeClient

log = logging.getLogger("agent-bridge.federation.runtime")
_SAMPLE_INTERVAL_S = 5.0
_RENEW_LEAD_S = 6.0
_SAMPLE_TIMEOUT_S = 12.0


def _project_source(
    name: str, raw: dict[str, Any], elapsed: float,
) -> CoverageSource:
    age, budget = raw.get("age_seconds"), raw.get("budget_s")
    state, health = raw.get("state"), raw.get("health")
    # Missing and unsupported readings never receive a lease.
    remaining = 0.0
    if state == "within_budget":
        if (
            isinstance(age, (int, float)) and not isinstance(age, bool) and 0 <= age < math.inf
            and isinstance(budget, (int, float)) and not isinstance(budget, bool)
            and 0 < budget <= MAX_VALIDITY_S
        ):
            remaining = max(0.0, budget - age - elapsed)
        if not remaining:
            state = "refreshing_exceeded" if raw.get("in_flight") is True else "exceeded"
    return CoverageSource.model_validate({
        "name": name,
        "authoritative": raw.get("authoritative") is not False,
        "state": state if state in ("within_budget", "exceeded", "refreshing_exceeded") else "unknown",
        "health": health if health in ("healthy", "degraded") else "unknown",
        "remaining_s": remaining,
    })


async def _observe(app: FastAPI, revision: int) -> tuple[CoveragePublication, float]:
    from .bridge_inventory import inventory

    started = time.monotonic()
    request = Request({"type": "http", "app": app, "headers": []})
    report = await inventory(request, local_only=True, transport_free=True)
    now = time.monotonic()
    offset = report.get("freshness_sample_offset_s")
    if (
        report.get("source_freshness_version") != 1 or not report.get("host")
        or not isinstance(offset, (int, float)) or isinstance(offset, bool)
        or not 0 <= offset <= now - started
    ):
        return CoveragePublication(
            revision=revision, complete_at_sample=None, activity_complete=None, sources=[],
        ), now
    elapsed = now - started - offset
    evidence = report["sources"]
    sources = [_project_source(name, evidence.get(name, {}), elapsed) for name in SNAPSHOT_SOURCES]
    sources.extend(
        _project_source(f"worktree:{name}", source, elapsed)
        for name, source in sorted(evidence["worktrees"].get("sources", {}).items())
        if source.get("authoritative") is True
    )
    complete = report.get("complete_authoritative") is True and all(
        source.state == "within_budget" and source.health == "healthy" for source in sources
    )
    activity = report.get("activity_complete")
    return CoveragePublication(
        revision=revision, complete_at_sample=complete,
        activity_complete=activity if complete and type(activity) is bool else None,
        sources=sources,
    ), now


class CoveragePublisher:
    def __init__(self, app: FastAPI, client: FederationSpokeClient) -> None:
        self._app = app
        self._client = client
        self._enabled = False
        self._generation = 0
        self._revision = 0
        self._next_sample = 0.0
        self._previous: tuple[CoveragePublication, float] | None = None
        self._task: asyncio.Task[None] | None = None

    def attach(self, *, enabled: bool) -> None:
        self._enabled = enabled
        self._generation += 1
        self._previous = None
        self._next_sample = 0.0

    def kick(self) -> None:
        now = time.monotonic()
        if (
            self._enabled and self._client.connected and now >= self._next_sample
            and (self._task is None or self._task.done())
        ):
            self._next_sample = now + _SAMPLE_INTERVAL_S
            self._task = asyncio.create_task(self._sample(self._generation, self._client.epoch))

    async def stop(self) -> None:
        self.attach(enabled=False)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _sample(self, generation: int, epoch: str) -> None:
        try:
            revision = self._revision + 1
            publication, sampled_at = await asyncio.wait_for(
                _observe(self._app, revision), timeout=_SAMPLE_TIMEOUT_S,
            )
        except Exception:
            log.debug("Local inventory coverage unavailable", exc_info=True)
            publication = CoveragePublication(
                revision=revision, complete_at_sample=None, activity_complete=None, sources=[],
            )
            sampled_at = time.monotonic()
        if (
            generation != self._generation or epoch != self._client.epoch
            or not self._client.connected or not self._changed(publication, sampled_at)
        ):
            return
        if self._client.enqueue_freshness(publication, sampled_at=sampled_at):
            self._previous = publication, sampled_at
            self._revision = publication.revision

    def _changed(self, publication: CoveragePublication, now: float) -> bool:
        if self._previous is None:
            return True
        previous, sent_at = self._previous
        if (
            previous.complete_at_sample != publication.complete_at_sample
            or previous.activity_complete != publication.activity_complete
            or len(previous.sources) != len(publication.sources)
        ):
            return True
        for old, new in zip(previous.sources, publication.sources, strict=True):
            if old.model_dump(exclude={"remaining_s"}) != new.model_dump(exclude={"remaining_s"}):
                return True
            old_remaining = old.remaining_s - (now - sent_at)
            if old.state == "within_budget":
                if new.remaining_s < old_remaining - 0.1:
                    return True
                if old_remaining <= _RENEW_LEAD_S and new.remaining_s > old_remaining + 0.1:
                    return True
        return False
