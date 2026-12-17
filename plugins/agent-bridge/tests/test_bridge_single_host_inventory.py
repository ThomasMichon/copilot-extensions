"""A single selected Bridge host is bounded by the fleet read, not the per-host share."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest


def _report(host: str) -> dict[str, Any]:
    return {
        "version": 1, "identity_version": 2, "activity_version": 1, "activity_complete": True,
        "complete": True, "sources": {},
        "bridges": [{
            "handle": f"session-{host}", "status": "idle", "control": "managed",
            "machine": host, "session_id": f"session-{host}", "live": True, "active": False,
        }],
    }


def _request(remote: Any) -> Any:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))


@pytest.mark.asyncio
async def test_single_slow_host_is_read_within_the_fleet_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import bridge_fleet_inventory as fleet

    monkeypatch.setattr(fleet, "HOST_TIMEOUT", 0.01)
    monkeypatch.setattr(fleet, "FLEET_TIMEOUT", 5.0)
    timeouts: list[float] = []

    async def remote(host: str, *, timeout: float = 15.0) -> dict[str, Any]:
        timeouts.append(timeout)
        await asyncio.sleep(0.05)
        return _report(host)

    result = await fleet.fleet_inventory(_request(remote), ["slow-host"])
    assert timeouts == [5.0]
    assert result["sources"]["hosts"]["slow-host"]["availability"] == "available"
    (row,) = result["bridges"]
    assert row["session_id"] == "session-slow-host"
