"""Compatibility entrypoint for Core's standalone Host observations."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from agent_procutil.daemon_observation import observe_instances
from agent_remote_driver.session_host.osutil import process_start_time
from agent_remote_driver.session_host.registered_inventory import (
    registered_hosts as _registered_hosts,
)

_Observation = tuple[list[dict[str, Any]], dict[str, Any]]
_READ_WAIT_SECONDS = 5.0


def registered_hosts() -> _Observation:
    return _registered_hosts(observer=observe_instances, birth_reader=process_start_time)


async def observe_registered_hosts(state: Any) -> _Observation:
    """Keep one app-owned filesystem read alive when a caller stops waiting."""
    loop = asyncio.get_running_loop()
    pending: asyncio.Future[_Observation] | None = getattr(state, "_registered_hosts_read", None)
    if pending is None or pending.done():
        pending = loop.create_future()
        state._registered_hosts_read = pending
        future = pending

        def publish(value: _Observation) -> None:
            if not future.done():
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
    if pending.get_loop() is not loop:
        return [], {"availability": "unavailable", "reason": "host_observation_pending"}
    try:
        return await asyncio.wait_for(asyncio.shield(pending), timeout=_READ_WAIT_SECONDS)
    except asyncio.TimeoutError:
        return [], {"availability": "unavailable", "reason": "host_observation_pending"}
