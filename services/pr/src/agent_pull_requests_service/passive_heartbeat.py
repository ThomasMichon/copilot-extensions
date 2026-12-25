"""Event-loop heartbeat and independent, bounded local projection sampling."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fleet_manager.gateway_service_handler import RequestDisconnected
from single_instance_lease import OperationLockedError
from agent_pull_requests.watch_replay_store import ReplayCallerExpired, ReplayStoreInvalid

from .readiness import PASSIVE_STATUS_NAME, SCHEMA

if TYPE_CHECKING:
    from agent_pull_requests.watch_service import WatchService

_SAMPLE_INTERVAL = 5


class PassiveHeartbeat:
    def __init__(
        self, service: WatchService, path: Path, publish: Callable[[Path, dict[str, Any]], bool],
    ) -> None:
        assert service.passive_view is not None
        self.service, self.path, self.publish = service, path.with_name(PASSIVE_STATUS_NAME), publish
        self.generation = service.passive_view.generation
        self._query: asyncio.Task[tuple[int, list[dict[str, Any]]]] | None = None
        self._next_sample = 0.0
        self._sampled_at: int | None = None
        self._coverage: list[dict[str, Any]] | None = None
        self._warn_at = 0.0
        self._last_adoption_ready = False

    def _sample(self) -> tuple[int, list[dict[str, Any]]]:
        coverage = self.service.passive_coverage()
        return int(time.time()), coverage

    def tick(self, legacy: dict[str, Any], *, stopping: bool, instant: int) -> None:
        monotonic = time.monotonic()
        if self._query is not None and self._query.done():
            try:
                self._sampled_at, self._coverage = self._query.result()
            except (OperationLockedError, ReplayCallerExpired):
                # Ordinary contention can use the previous sample until it expires.
                self._next_sample = monotonic
            except (RequestDisconnected, ReplayStoreInvalid, OSError, ValueError):
                self._coverage, self._sampled_at = None, None
            self._query = None
        live = self.service.passive_live()
        draining = stopping or legacy["draining"]
        connector_ready = live and not draining and self.service.passive_connector_ready()
        adoption_ready = bool(legacy["ready"] and not stopping)
        if adoption_ready and not self._last_adoption_ready:
            self._next_sample = monotonic
        self._last_adoption_ready = adoption_ready
        if connector_ready and self._query is None and monotonic >= self._next_sample:
            self._query = asyncio.create_task(asyncio.to_thread(self._sample))
            self._next_sample = monotonic + _SAMPLE_INTERVAL
        sampled = self._sampled_at is not None and 0 <= instant - self._sampled_at <= 2 * _SAMPLE_INTERVAL
        try:
            self.publish(self.path, {
                "schema": SCHEMA, "version": 2, "generation": self.generation,
                "observed_at": instant, "expires_at": instant + 3,
                "live": live, "serve_ready": connector_ready and sampled,
                "adoption_ready": adoption_ready, "draining": draining,
                "coverage_observed_at": self._sampled_at if sampled else None,
                "coverage": self._coverage if sampled else None,
                **{key: legacy[key] for key in ("read_deferrals", "rebuild_blocked") if key in legacy},
            })
        except OSError:
            if monotonic >= self._warn_at:
                self._warn_at = monotonic + 60
                logging.getLogger(__name__).warning("PR passive status publication unavailable")

    async def close(self) -> None:
        if self._query is not None:
            await asyncio.gather(self._query, return_exceptions=True)
