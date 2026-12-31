"""Passive monitor readiness and bind-collision recovery within one startup budget."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from zdd.cutover import CutoverError

from . import status_monitor_health

if TYPE_CHECKING:
    from zdd.cutover_result import CutoverResult

    from .status_monitor_cutover import ControlClient
    from .status_monitor_health import HealthSurface

PREPARED_PORT_BUSY_EXIT = 75
_BUSY_SUCCESSOR_PORT = "status monitor successor exited before binding: address already in use"
_PREPARATION_PROBE_TIMEOUT_S = 0.5


class _PreparationClient:
    def __init__(self, client: ControlClient, remaining: Callable[[], float]) -> None:
        self.client = client
        self.remaining = remaining

    def health(self) -> dict[str, Any]:
        timeout = min(self.remaining(), _PREPARATION_PROBE_TIMEOUT_S)
        return self.client._request("health", total_timeout=timeout)


class Preparation:
    def __init__(self, health_timeout: float, *, retry_bind: bool, clock: Callable[[], float]) -> None:
        self.health_timeout = health_timeout
        self.retry_bind = retry_bind
        self.clock = clock
        self.deadline = 0.0

    def _remaining(self) -> float:
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise CutoverError("status-monitor preparation deadline exceeded")
        return remaining

    def check(
        self, handle: Any, directory: Path, make_client: Callable[[str], ControlClient],
        capabilities: set[str],
    ) -> Callable[[str, int], bool]:
        def preparation_client(url: str) -> HealthSurface:
            return _PreparationClient(make_client(url), self._remaining)

        check = status_monitor_health.prepared_check(
            handle, directory, preparation_client if self.retry_bind else make_client,
            supported_capabilities=capabilities,
        )
        if not self.retry_bind:
            return check

        def check_preparation(host: str, port: int) -> bool:
            self._remaining()
            if handle.poll() == PREPARED_PORT_BUSY_EXIT:
                raise CutoverError(_BUSY_SUCCESSOR_PORT)
            ready = check(host, port)
            self._remaining()
            return ready

        return check_preparation

    def run(self, cutover: Callable[..., CutoverResult], drain_timeout: float, **kwargs: Any) -> CutoverResult:
        self.deadline = self.clock() + self.health_timeout
        result = cutover(
            health_timeout=self.health_timeout, drain_timeout=drain_timeout, force=False, **kwargs,
        )
        remaining = self.deadline - self.clock()
        if (
            self.retry_bind and remaining > 0 and result.error == _BUSY_SUCCESSOR_PORT
            and result.rolled_back and not result.committed and not result.publication_uncertain
        ):
            failed_port = result.new_port
            result = cutover(health_timeout=remaining, drain_timeout=drain_timeout, force=False, **kwargs)
            result.steps.insert(0, f"successor bind collision on port {failed_port}; retried after rollback")
        return result
