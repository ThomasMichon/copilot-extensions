"""Focused tests for WatchService / WatchGateway / repository_gateway webhook-ping wake."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fleet_manager.gateway_service_handler import (
    BoundedServiceResponse,
    CallerContext,
    ServiceRequest,
    ServiceResponse,
)
from fleet_manager.local_service_handler import LocalCallerContext, LocalServiceRequest

from agent_pull_requests.repository_contract import PROTOCOL as REPO_PROTOCOL
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_gateway import WatchGateway, WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.watch_service import WatchService


class _FakeConnector:
    def __init__(self) -> None:
        self.connected = asyncio.Event()

    async def run(self, stop: asyncio.Event) -> None:
        self.connected.set()
        await stop.wait()


def _make_fleet_service(
    tmp_path: Path,
    now: int,
    *,
    interval: float,
    min_wake_interval: float,
) -> tuple[WatchService, list[float]]:
    store = ReplayStore(tmp_path, "ns-wake", clock=lambda: now)
    scope = ConsumerScope("consumer-1", "acc-1", "owner/project")
    binding = WatchScopeBinding("caller-1", "project", scope)
    obs = NativeObservationBinding("acc-1", "owner/project", sys.executable)
    cycles: list[float] = []

    async def _token() -> str:
        return "tok"

    service = WatchService(
        store,
        fleet="fleet-a",
        gateway="gw-a",
        slot="slot-a",
        bindings=(binding,),
        observations=(obs,),
        gateway_origin="https://gateway.example",
        access_token_callback=_token,
        proof_key=object(),
        authority=lambda: now + 3600,
        checkpoint=lambda: None,
        interval=interval,
        min_wake_interval=min_wake_interval,
    )
    service.connector = _FakeConnector()

    def fake_cycle(**_kwargs: Any) -> dict[str, Any]:
        cycles.append(time.monotonic())
        return {"status": "observed", "observed": 1, "unavailable": 0, "unbound": 0}

    service.observer.cycle = fake_cycle  # type: ignore[method-assign]
    service._begin_start()
    service._tasks = (
        asyncio.create_task(service.connector.run(service._stop)),
        asyncio.create_task(service._observe()),
    )
    return service, cycles


def test_watch_service_webhook_ping_wake_coalescing_and_cooldown_bounds(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000

        # 1. Long interval + cooldown: burst pings coalesce and honor min_wake_interval spacing.
        svc1, cycles1 = _make_fleet_service(
            tmp_path / "s1", now, interval=60.0, min_wake_interval=0.2,
        )
        try:
            deadline = time.monotonic() + 5.0
            while len(cycles1) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(cycles1) == 1

            first = svc1.notify_refresh("project")
            second = svc1.notify_refresh("project")
            assert first == {"accepted": True, "coalesced": False, "target": "project"}
            assert second == {"accepted": True, "coalesced": True, "target": "project"}

            deadline = time.monotonic() + 5.0
            while len(cycles1) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(cycles1) == 2
            elapsed = cycles1[1] - cycles1[0]
            assert 0.15 <= elapsed < 5.0
            stats = svc1.webhook_status()
            assert stats["accepted"] == 1
            assert stats["coalesced"] == 1
            assert stats["last_ping_at"] == now
        finally:
            await svc1.close(timeout=5.0)

        # 2. Short interval < min_wake_interval: wake delay is capped at periodic poll deadline.
        svc2, cycles2 = _make_fleet_service(
            tmp_path / "s2", now, interval=0.15, min_wake_interval=5.0,
        )
        try:
            deadline = time.monotonic() + 5.0
            while len(cycles2) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            svc2.notify_refresh("project")
            deadline = time.monotonic() + 2.0
            while len(cycles2) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(cycles2) == 2
            assert cycles2[1] - cycles2[0] < 1.5
        finally:
            await svc2.close(timeout=5.0)

        # 3. Stopping during cooldown exits promptly without waiting out min_wake_interval.
        svc3, cycles3 = _make_fleet_service(
            tmp_path / "s3", now, interval=60.0, min_wake_interval=10.0,
        )
        try:
            deadline = time.monotonic() + 5.0
            while len(cycles3) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            svc3.notify_refresh("project")
            await asyncio.sleep(0.05)
            stop_started = time.monotonic()
            await svc3.close(timeout=5.0)
            assert time.monotonic() - stop_started < 2.0
        finally:
            if not svc3.status()["closed"]:
                await svc3.close(timeout=5.0)

    asyncio.run(scenario())


@pytest.mark.parametrize("observed", [0, 1])
def test_webhook_burst_waits_for_inventory_cadence_while_degraded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, observed: int,
) -> None:
    async def scenario() -> None:
        service, cycles = _make_fleet_service(
            tmp_path, 1_700_000_000, interval=0.4, min_wake_interval=0.01,
        )

        def fake_cycle(**_kwargs: Any) -> dict[str, Any]:
            cycles.append(time.monotonic())
            unavailable = int(len(cycles) == 1)
            return {"status": "observed", "observed": observed if unavailable else 1,
                    "unavailable": unavailable, "unbound": 0}

        service.observer.cycle = fake_cycle  # type: ignore[method-assign]
        try:
            async def first_result() -> None:
                while service._last_cycle is None:
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(first_result(), 2.0)
            assert not service.status()["ready"]
            assert service.notify_refresh("project")["accepted"]
            assert service.notify_refresh("project")["coalesced"]

            async def recovered() -> None:
                while not service.status()["ready"]:
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(recovered(), 3.0)
            assert len(cycles) == 2
            assert cycles[1] - cycles[0] >= 0.35
        finally:
            await service.close(timeout=5.0)

    asyncio.run(scenario())
    assert f"observed={observed} unavailable=1 unbound=0" in caplog.text


def test_watch_gateway_and_repository_gateway_accept_webhook_ping(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000
        # 1. Fleet Gateway channel (/v1/watch/<target>/webhook-ping)
        store_gw = ReplayStore(tmp_path / "gw", "ns-gw", clock=lambda: now)
        store_gw.provision()
        scope = ConsumerScope("consumer-1", "acc-1", "owner/project")
        wakes: list[str] = []

        def record_gw_wake(target: str) -> dict[str, Any]:
            wakes.append(target)
            return {"accepted": True, "coalesced": False, "target": target}

        gw = WatchGateway(
            store_gw,
            fleet="fleet-a",
            gateway="gw-a",
            slot="slot-a",
            bindings=(WatchScopeBinding("caller-1", "project", scope),),
            on_wake=record_gw_wake,
        )
        # Fleet capabilities advertises webhook-ping via header while preserving legacy JSON body.
        gw_cap_req = ServiceRequest(
            CallerContext("fleet-a", "gw-a", "slot-a", "caller-1", now + 60),
            "GET",
            "/v1/watch/project/capabilities",
            (),
            b"",
        )
        gw_cap_resp = await gw.handle(gw_cap_req)
        assert isinstance(gw_cap_resp, ServiceResponse)
        assert gw_cap_resp.status == 200
        ct = dict(gw_cap_resp.headers).get("content-type", "")
        assert ct.startswith("application/json")
        assert 'webhook-ping="v1"' in ct
        assert set(json.loads(gw_cap_resp.body)) == {
            "protocol", "operations", "max_batch", "max_batch_bytes", "receipt_retention_seconds",
        }

        # Legacy Fleet peer (on_wake=None) omits webhook-ping param and returns 503.
        gw_legacy = WatchGateway(
            store_gw,
            fleet="fleet-a",
            gateway="gw-a",
            slot="slot-a",
            bindings=(WatchScopeBinding("caller-1", "project", scope),),
            on_wake=None,
        )
        legacy_cap = await gw_legacy.handle(gw_cap_req)
        assert isinstance(legacy_cap, ServiceResponse)
        assert legacy_cap.status == 200
        assert "webhook-ping=" not in dict(legacy_cap.headers).get("content-type", "")

        req = ServiceRequest(
            CallerContext("fleet-a", "gw-a", "slot-a", "caller-1", now + 60),
            "POST",
            "/v1/watch/project/webhook-ping",
            (("content-type", "application/json"),),
            json.dumps({"event": "pull_request", "delivery_id": "d-1"}).encode("utf-8"),
        )
        legacy_ping = await gw_legacy.handle(req)
        assert isinstance(legacy_ping, ServiceResponse)
        assert legacy_ping.status == 503
        assert json.loads(legacy_ping.body)["error"] == "webhook_ping_unavailable"

        resp = await gw.handle(req)
        assert isinstance(resp, (ServiceResponse, BoundedServiceResponse))
        assert resp.status == 202
        assert json.loads(resp.body) == {"accepted": True, "coalesced": False, "target": "project"}
        assert wakes == ["project"]

        # 2. Local Unix-socket repository gateway (/v1/repositories/<target>/webhook-ping)
        store_loc = ReplayStore(
            tmp_path / "loc",
            "ns-loc",
            clock=lambda: now,
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        identity = RepositoryIdentity(
            namespace="ns-loc",
            provider="gitea",
            endpoint="https://forge.example",
            account="observer",
            repo="owner/project",
        )
        proj = RepositoryProjection(store_loc, (identity,))
        loc_scope = ConsumerScope("consumer-1", identity.key, "owner/project")
        loc_wakes: list[str] = []

        def record_loc_wake(target: str) -> dict[str, Any]:
            loc_wakes.append(target)
            return {"accepted": True, "coalesced": False, "target": target}

        loc_gw = WatchGateway(
            store_loc,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("caller-1", "project", loc_scope),),
            local=True,
            repositories=proj,
            on_wake=record_loc_wake,
        )
        cap_req = LocalServiceRequest(
            LocalCallerContext("ns-loc", "caller-1", now + 60),
            "GET",
            "/v1/repositories/project/capabilities",
            (),
            b"",
        )
        cap_resp = await loc_gw.handle_local(cap_req)
        assert isinstance(cap_resp, (ServiceResponse, BoundedServiceResponse))
        assert cap_resp.status == 200
        cap_doc = json.loads(cap_resp.body)
        assert cap_doc["webhook_ping"] == {
            "protocol": "agent-pull-requests.webhook-ping/v1",
            "supported": True,
        }

        loc_body = json.dumps(
            {
                "protocol": REPO_PROTOCOL,
                "namespace": "ns-loc",
                "repository_key": identity.key,
                "request": {"event": "pull_request_review"},
            }
        ).encode("utf-8")
        loc_req = LocalServiceRequest(
            LocalCallerContext("ns-loc", "caller-1", now + 60),
            "POST",
            "/v1/repositories/project/webhook-ping",
            (("content-type", "application/json"),),
            loc_body,
        )
        loc_resp = await loc_gw.handle_local(loc_req)
        assert isinstance(loc_resp, (ServiceResponse, BoundedServiceResponse))
        assert loc_resp.status == 202
        parsed = json.loads(loc_resp.body)
        assert parsed["result"] == {"accepted": True, "coalesced": False, "target": "project"}
        assert loc_wakes == ["project"]

    asyncio.run(scenario())


def test_mid_sweep_invalidations_wait_for_post_completion_cooldown_and_coalesce(
    tmp_path: Path,
) -> None:
    """Invalidations arriving before a slow sweep finishes must coalesce and wait
    min_wake_interval after sweep completion rather than spinning back-to-back."""
    async def scenario() -> None:
        now = 1_700_000_000
        starts: list[float] = []
        finishes: list[float] = []
        sweep_duration = 0.25
        min_wake = 0.2

        store = ReplayStore(tmp_path / "slow", "ns-slow", clock=lambda: now)
        scope = ConsumerScope("consumer-1", "acc-1", "owner/project")
        binding = WatchScopeBinding("caller-1", "project", scope)
        obs = NativeObservationBinding("acc-1", "owner/project", sys.executable)

        async def _token() -> str:
            return "tok"

        svc = WatchService(
            store,
            fleet="fleet-a",
            gateway="gw-a",
            slot="slot-a",
            bindings=(binding,),
            observations=(obs,),
            gateway_origin="https://gateway.example",
            access_token_callback=_token,
            proof_key=object(),
            authority=lambda: now + 3600,
            checkpoint=lambda: None,
            interval=60.0,
            min_wake_interval=min_wake,
        )
        svc.connector = _FakeConnector()

        def slow_cycle(**_kwargs: Any) -> dict[str, Any]:
            starts.append(time.monotonic())
            time.sleep(sweep_duration)
            finishes.append(time.monotonic())
            return {"status": "observed", "observed": 1, "unavailable": 0, "unbound": 0}

        svc.observer.cycle = slow_cycle  # type: ignore[method-assign]
        svc._begin_start()
        svc._tasks = (
            asyncio.create_task(svc.connector.run(svc._stop)),
            asyncio.create_task(svc._observe()),
        )
        try:
            deadline = time.monotonic() + 5.0
            while len(starts) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(starts) == 1 and len(finishes) == 0

            # Deliver multiple invalidations BEFORE sweep 1 finishes.
            p1 = svc.notify_refresh("project")
            p2 = svc.notify_refresh("project")
            assert p1 == {"accepted": True, "coalesced": False, "target": "project"}
            assert p2 == {"accepted": True, "coalesced": True, "target": "project"}

            # Wait for sweep 1 to finish, then deliver another ping during the settle window.
            deadline = time.monotonic() + 5.0
            while len(finishes) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            p3 = svc.notify_refresh("project")
            assert p3 == {"accepted": True, "coalesced": True, "target": "project"}

            # Wait for sweep 2 to start and verify a real post-completion quiet window.
            deadline = time.monotonic() + 5.0
            while len(starts) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(starts) == 2
            gap_after_finish = starts[1] - finishes[0]
            assert gap_after_finish >= min_wake * 0.75, (
                f"expected post-completion cooldown >= {min_wake * 0.75:.3f}s, "
                f"got {gap_after_finish:.3f}s"
            )
            stats = svc.webhook_status()
            assert stats["accepted"] == 1
            assert stats["coalesced"] == 2
        finally:
            await svc.close(timeout=5.0)

    asyncio.run(scenario())


def test_watch_service_default_cadence_honors_15s_wake_floor(tmp_path: Path) -> None:
    """Default WatchService interval (30s) exceeds default min_wake_interval (15s)
    so omitted-argument construction preserves the 15s early-wake cooldown."""
    now = 1_700_000_000
    store = ReplayStore(tmp_path / "defaults", "ns-defaults", clock=lambda: now)
    scope = ConsumerScope("consumer-1", "acc-1", "owner/project")
    binding = WatchScopeBinding("caller-1", "project", scope)
    obs = NativeObservationBinding("acc-1", "owner/project", sys.executable)

    async def _token() -> str:
        return "tok"

    svc = WatchService(
        store,
        fleet="fleet-a",
        gateway="gw-a",
        slot="slot-a",
        bindings=(binding,),
        observations=(obs,),
        gateway_origin="https://gateway.example",
        access_token_callback=_token,
        proof_key=object(),
        authority=lambda: now + 3600,
        checkpoint=lambda: None,
    )
    assert svc.interval == 30.0
    assert svc._min_wake_interval == 15.0
    assert svc.interval > svc._min_wake_interval
