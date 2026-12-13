"""Focused tests for WatchService / WatchGateway / repository_gateway webhook-ping wake."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from fleet_manager.gateway_service_handler import CallerContext, ServiceRequest
from fleet_manager.local_service_handler import LocalCallerContext, LocalServiceRequest

from agent_pull_requests.repository_contract import PROTOCOL as REPO_PROTOCOL
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.watch_gateway import WatchGateway, WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.watch_service import WatchService


def test_watch_service_webhook_ping_wakes_early_and_coalesces_bursts(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000
        store = ReplayStore(
            tmp_path,
            "ns-wake",
            clock=lambda: now,
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        identity = RepositoryIdentity(
            namespace="ns-wake",
            provider="gitea",
            endpoint="https://forge.example",
            account="observer",
            repo="owner/project",
        )
        scope = ConsumerScope("consumer-1", identity.key, "owner/project")
        binding = WatchScopeBinding("caller-1", "project", scope)
        cycles: list[float] = []

        class _FakeConnector:
            def __init__(self) -> None:
                self.connected = asyncio.Event()

            async def run(self, stop: asyncio.Event) -> None:
                self.connected.set()
                await stop.wait()

        obs = NativeObservationBinding(
            account=identity.key,
            repo="owner/project",
            command="/usr/bin/true",
            credential_command=("/usr/bin/true",),
            repository_identity=identity,
            inventory_config=str(tmp_path / "cfg.yaml"),
        )
        with tempfile.TemporaryDirectory(prefix="aprw-") as sock_dir:
            service = WatchService(
                store,
                fleet=None,
                gateway=None,
                slot=None,
                bindings=(binding,),
                observations=(obs,),
                gateway_origin=None,
                access_token_callback=None,
                proof_key=None,
                authority=lambda: now + 3600,
                checkpoint=lambda: None,
                interval=60.0,
                min_wake_interval=0.05,
                local_socket=Path(sock_dir) / "w.sock",
                local_peers=((os.getuid(), "caller-1"),),
            )
            service.connector = _FakeConnector()

            def fake_cycle(**_kwargs: Any) -> dict[str, Any]:
                cycles.append(time.monotonic())
                return {"status": "observed", "observed": 1, "unavailable": 0, "unbound": 0}

            service.observer.cycle = fake_cycle  # type: ignore[method-assign]
            service.observer.repositories = None
            service._begin_start()
            service._tasks = (
                asyncio.create_task(service.connector.run(service._stop)),
                asyncio.create_task(service._observe()),
            )
            try:
                deadline = time.monotonic() + 5.0
                while len(cycles) < 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                assert len(cycles) == 1

                # Two rapid webhook pings coalesce into a single early wake (< 60s interval).
                first = service.notify_refresh("project")
                second = service.notify_refresh("project")
                assert first == {"accepted": True, "coalesced": False, "target": "project"}
                assert second == {"accepted": True, "coalesced": True, "target": "project"}

                deadline = time.monotonic() + 5.0
                while len(cycles) < 2 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                assert len(cycles) == 2
                assert cycles[1] - cycles[0] < 5.0
                stats = service.webhook_status()
                assert stats["accepted"] == 1
                assert stats["coalesced"] == 1
                assert stats["last_ping_at"] == now
            finally:
                await service.close(timeout=5.0)

    asyncio.run(scenario())


def test_watch_gateway_and_repository_gateway_accept_webhook_ping(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000
        # 1. Fleet Gateway channel (/v1/watch/<target>/webhook-ping)
        store_gw = ReplayStore(tmp_path / "gw", "ns-gw", clock=lambda: now)
        scope = ConsumerScope("consumer-1", "acc-1", "owner/project")
        wakes: list[str] = []
        gw = WatchGateway(
            store_gw,
            fleet="fleet-a",
            gateway="gw-a",
            slot="slot-a",
            bindings=(WatchScopeBinding("caller-1", "project", scope),),
            on_wake=lambda t: (
                wakes.append(t) or {"accepted": True, "coalesced": False, "target": t}
            ),
        )
        req = ServiceRequest(
            CallerContext("fleet-a", "gw-a", "slot-a", "caller-1", now + 60),
            "POST",
            "/v1/watch/project/webhook-ping",
            (("content-type", "application/json"),),
            json.dumps({"event": "pull_request", "delivery_id": "d-1"}).encode("utf-8"),
        )
        resp = await gw.handle(req)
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
        from agent_pull_requests.repository_projection import RepositoryProjection

        proj = RepositoryProjection(store_loc, (identity,))
        loc_scope = ConsumerScope("consumer-1", identity.key, "owner/project")
        loc_wakes: list[str] = []
        loc_gw = WatchGateway(
            store_loc,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("caller-1", "project", loc_scope),),
            local=True,
            repositories=proj,
            on_wake=lambda t: (
                loc_wakes.append(t) or {"accepted": True, "coalesced": False, "target": t}
            ),
        )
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
        assert loc_resp.status == 202
        parsed = json.loads(loc_resp.body)
        assert parsed["result"] == {"accepted": True, "coalesced": False, "target": "project"}
        assert loc_wakes == ["project"]

    asyncio.run(scenario())
