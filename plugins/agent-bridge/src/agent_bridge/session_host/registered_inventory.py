"""Compatibility entrypoint for Core's standalone Host observations."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from agent_procutil.daemon_observation import observe_instances
from agent_remote_driver.session_host.osutil import process_start_time
from agent_remote_driver.session_host.registered_inventory import (
    registered_hosts as _registered_hosts,
)

from ..inventory_freshness import Snapshot

_Observation = tuple[list[dict[str, Any]], dict[str, Any]]
_READ_WAIT_SECONDS = 5.0
_FRESHNESS_BUDGET = 30.0


def registered_hosts() -> _Observation:
    return _registered_hosts(observer=observe_instances, birth_reader=process_start_time)


def cached_registered_hosts(state: Any) -> _Observation:
    """Return the latest fresh completed standalone Host observation without blocking."""
    last: tuple[_Observation, float] | _Observation | None = getattr(
        state, "_registered_hosts_last", None,
    )
    if last is not None:
        if isinstance(last, tuple) and len(last) == 2 and isinstance(last[1], float):
            value, observed_at = last
            if time.monotonic() - observed_at <= _FRESHNESS_BUDGET:
                return value
            return [], {"availability": "stale", "reason": "host_observation_stale"}
        return last
    active: tuple[asyncio.Future[_Observation], Snapshot] | None = getattr(
        state, "_registered_hosts_read", None,
    )
    if active is not None and not active[0].done():
        return [], {"availability": "unknown", "reason": "observation_in_flight"}
    return [], {"availability": "unknown", "reason": "not_yet_observed"}


async def observe_registered_hosts(
    state: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any], Snapshot]:
    """Keep one app-owned filesystem read alive when a caller stops waiting."""
    loop = asyncio.get_running_loop()
    active: tuple[asyncio.Future[_Observation], Snapshot] | None = getattr(
        state, "_registered_hosts_read", None,
    )
    if active is None or active[0].done():
        future: asyncio.Future[_Observation] = loop.create_future()
        snapshot = Snapshot(_FRESHNESS_BUDGET)
        active = state._registered_hosts_read = (future, snapshot)

        def publish(value: _Observation) -> None:
            state._registered_hosts_last = (value, time.monotonic())
            if not future.done():
                snapshot.finish(value[1])
                future.set_result(value)

        def read() -> None:
            try:
                value = registered_hosts()
            except Exception as error:
                value = [], {"availability": "unavailable", "reason": type(error).__name__}
            try:
                loop.call_soon_threadsafe(publish, value)
            except RuntimeError:
                pass  # The app closed; this read-only daemon thread cannot pin process exit.

        try:
            threading.Thread(target=read, name="bridge-host-inventory", daemon=True).start()
        except RuntimeError:
            publish(([], {"availability": "unavailable", "reason": "host_observation_unavailable"}))
    pending, timing = active
    if pending.get_loop() is not loop:
        return [], {"availability": "unavailable", "reason": "host_observation_pending"}, timing
    try:
        rows, evidence = await asyncio.wait_for(asyncio.shield(pending), timeout=_READ_WAIT_SECONDS)
        return rows, evidence, timing
    except asyncio.TimeoutError:
        return [], {"availability": "unavailable", "reason": "host_observation_pending"}, timing
