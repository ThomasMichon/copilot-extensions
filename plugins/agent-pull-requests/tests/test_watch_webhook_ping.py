"""Focused tests for WatchService / WatchGateway / repository_gateway webhook-ping wake."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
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
    obs = NativeObservationBinding("acc-1", "owner/project", "/usr/bin/true")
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


def test_watch_gateway_and_repository_gateway_accept_webhook_ping(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000
        # 1. Fleet Gateway channel (/v1/watch/<target>/webhook-ping)
        store_gw = ReplayStore(tmp_path / "gw", "ns-gw", clock=lambda: now)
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
        req = ServiceRequest(
            CallerContext("fleet-a", "gw-a", "slot-a", "caller-1", now + 60),
            "POST",
            "/v1/watch/project/webhook-ping",
            (("content-type", "application/json"),),
            json.dumps({"event": "pull_request", "delivery_id": "d-1"}).encode("utf-8"),
        )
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux private local ingress required")
def test_local_client_webhook_ping_over_real_ingress_new_and_legacy_peer(tmp_path: Path) -> None:
    from agent_pull_requests_service.local_client import LocalClient, LocalWebhookUnsupported

    from agent_pull_requests.watch_local import LocalIngress

    async def scenario() -> None:
        now = int(time.time())
        identity = RepositoryIdentity(
            namespace="ns-unix",
            provider="gitea",
            endpoint="https://forge.example",
            account="observer",
            repo="owner/project",
        )
        loc_scope = ConsumerScope("consumer-1", identity.key, "owner/project")

        # 1. Modern peer advertises webhook_ping and accepts bound POST -> 202.
        store_new = ReplayStore(
            tmp_path / "new",
            "ns-unix",
            clock=lambda: now,
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        proj_new = RepositoryProjection(store_new, (identity,))
        wakes: list[str] = []

        def record_wake(target: str) -> dict[str, Any]:
            wakes.append(target)
            return {"accepted": True, "coalesced": False, "target": target}

        gw_new = WatchGateway(
            store_new,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("caller-1", "project", loc_scope),),
            local=True,
            repositories=proj_new,
            on_wake=record_wake,
        )
        with tempfile.TemporaryDirectory(prefix="aprwh-") as sock_dir:
            sock_path = Path(sock_dir) / "new.sock"
            ingress = LocalIngress(
                path=sock_path,
                namespace="ns-unix",
                peers=((os.getuid(), "caller-1"),),
                handler=gw_new.handle_local,
                operation_seconds=30,
            )
            stop = asyncio.Event()
            task = asyncio.create_task(ingress.run(stop))
            try:
                await asyncio.wait_for(ingress.connected.wait(), timeout=5.0)
                client = LocalClient(sock_path, "ns-unix", "project")
                result = await asyncio.to_thread(
                    client.webhook_ping, event="pull_request", delivery_id="unix-1",
                )
                assert client.webhook_ping_supported is True
                assert result == {"accepted": True, "coalesced": False, "target": "project"}
                assert wakes == ["project"]
            finally:
                stop.set()
                await task

        # 2. Legacy peer omits webhook_ping capability -> explicit LocalWebhookUnsupported.
        store_old = ReplayStore(
            tmp_path / "old",
            "ns-unix",
            clock=lambda: now,
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        proj_old = RepositoryProjection(store_old, (identity,))
        gw_old = WatchGateway(
            store_old,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("caller-1", "project", loc_scope),),
            local=True,
            repositories=proj_old,
            on_wake=None,
        )
        with tempfile.TemporaryDirectory(prefix="aprwh-") as sock_dir:
            sock_path = Path(sock_dir) / "old.sock"
            ingress = LocalIngress(
                path=sock_path,
                namespace="ns-unix",
                peers=((os.getuid(), "caller-1"),),
                handler=gw_old.handle_local,
                operation_seconds=30,
            )
            stop = asyncio.Event()
            task = asyncio.create_task(ingress.run(stop))
            try:
                await asyncio.wait_for(ingress.connected.wait(), timeout=5.0)
                client = LocalClient(sock_path, "ns-unix", "project")
                with pytest.raises(LocalWebhookUnsupported):
                    await asyncio.to_thread(client.webhook_ping, event="pull_request")
                assert client.webhook_ping_supported is False
            finally:
                stop.set()
                await task

    asyncio.run(scenario())
