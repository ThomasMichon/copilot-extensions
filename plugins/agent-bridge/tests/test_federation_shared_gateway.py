"""Real-TLS end-to-end tests for agent-bridge Hub federation over the shared Fleet Gateway."""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml
from fleet_manager import gateway_service_server as gw_server
from fleet_manager.gateway_bootstrap import (
    BRIDGE_SLOT_TEMPLATE,
    add_slot_to_policy,
    init_gateway_bundle,
)
from fleet_manager.gateway_service_listener import Listener

from agent_bridge.federation_bridge_projection import BridgeInventoryPublication
from agent_bridge.federation_config import FederationHubConfig, FederationSpokeConfig
from agent_bridge.federation_config_cli import update_federation
from agent_bridge.federation_gateway_client import (
    CONDUIT_SCHEMA,
    CONDUIT_VERSION,
    FederationGatewayConfig,
    GatewayHubCallerClient,
    open_gateway_websocket,
)
from agent_bridge.federation_hub_gateway import (
    GATEWAY_CONFIG_SCHEMA,
    GATEWAY_CONFIG_VERSION,
    BridgeGatewayAdapter,
    BridgeHubGatewayConfig,
)
from agent_bridge.federation_spoke_client import FederationSpokeClient
from agent_bridge.federation_wire import (
    FleetReflectionDeltaFrame,
    FleetReflectionSnapshotFrame,
    HelloFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    SnapshotFrame,
)


def _write_conduit(
    path: Path,
    *,
    origin: str,
    host: str,
    port: int,
    now: float,
    generation: str = "gen-1",
) -> None:
    path.write_text(
        json.dumps({
            "schema": CONDUIT_SCHEMA,
            "version": CONDUIT_VERSION,
            "gateway_origin": origin,
            "connect_host": host,
            "connect_port": port,
            "generation": generation,
            "state": "ready",
            "expires_at": now + 8.0,
        }),
        encoding="utf-8",
    )


async def _start_tcp_forwarder(
    target_host: str, target_port: int,
) -> tuple[asyncio.AbstractServer, int, list[asyncio.StreamWriter]]:
    """Minimal loopback TCP forwarder simulating a distinct conduit endpoint."""
    writers: list[asyncio.StreamWriter] = []

    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
            except OSError:
                pass

    async def _handle(
        client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter,
    ) -> None:
        try:
            up_r, up_w = await asyncio.open_connection(target_host, target_port)
        except OSError:
            client_w.close()
            return
        writers.extend([client_w, up_w])
        t1 = asyncio.create_task(_pipe(client_r, up_w))
        t2 = asyncio.create_task(_pipe(up_r, client_w))
        await asyncio.gather(t1, t2, return_exceptions=True)

    srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
    sock = srv.sockets[0]
    port = int(sock.getsockname()[1])
    return srv, port, writers


class _SharedGatewayBridgeRig:
    """Real TLS Fleet Gateway + BridgeGatewayAdapter + loopback conduit."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "gw"
        self.now = int(time.time())
        self.bundle = init_gateway_bundle(
            output_dir=self.root,
            fleet="demo-fleet",
            gateway="ctrl-gw",
            host="127.0.0.1",
            port=8443,
            origin="https://127.0.0.1:8443",
            remote=False,
            container_tls_dir=str(self.root / "tls"),
            now_epoch=self.now,
        )
        self.policy_path = Path(self.bundle["files"]["policy"])
        self.keys_dir = Path(self.bundle["files"]["keys_dir"])
        self.ca_path = Path(self.bundle["files"]["ca_cert"])
        add_slot_to_policy(
            policy_path=self.policy_path,
            keys_dir=self.keys_dir,
            slot=BRIDGE_SLOT_TEMPLATE,
            callers=[
                ("bridge-caller", ("DELETE", "GET", "PATCH", "POST", "PUT")),
                ("spoke-alpha-key", ("GET", "POST")),
                ("spoke-beta-key", ("GET", "POST")),
            ],
            now_epoch=self.now + 1,
        )
        self.conduit_path = tmp_path / "gateway-conduit.json"
        self.serving: gw_server.Serving | None = None
        self.origin = ""
        self.adapter: BridgeGatewayAdapter | None = None
        self._stop = asyncio.Event()
        self._adapter_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _SharedGatewayBridgeRig:
        listener = Listener(
            fleet="demo-fleet",
            gateway="ctrl-gw",
            host="127.0.0.1",
            port=0,
            origin="https://127.0.0.1:0",
            certificate=str(self.root / "tls" / "server-cert.pem"),
            key=str(self.root / "tls" / "server-key.pem"),
            remote=False,
        )
        self.serving = await gw_server.start(
            listener,
            self.policy_path,
            reload_interval=0.1,
            clock=lambda: int(time.time()),
        )
        self.origin = self.serving.origin
        parsed = urlsplit(self.origin)
        assert parsed.hostname is not None and parsed.port is not None
        # Align audience to ephemeral test listener origin.
        doc = json.loads(self.policy_path.read_text(encoding="utf-8"))
        doc["identity"]["audience"] = self.origin
        doc["manifest"]["revision"] += 1
        self.policy_path.write_text(json.dumps(doc), encoding="utf-8")
        await self.state.reload()

        _write_conduit(
            self.conduit_path,
            origin=self.origin,
            host=parsed.hostname,
            port=parsed.port,
            now=time.time(),
        )
        gw_cfg = BridgeHubGatewayConfig(
            fleet="demo-fleet",
            gateway="ctrl-gw",
            slot="bridge",
            gateway_origin=self.origin,
            gateway_ca=str(self.ca_path),
            proof_key_file=str(self.keys_dir / "fleet-bridge.pem"),
            service_principal="fleet-bridge",
            caller_principals=("bridge-caller",),
            spoke_principals={
                "spoke-alpha-key": "spoke-alpha",
                "spoke-beta-key": "spoke-beta",
            },
            reflection_spokes=("spoke-alpha", "spoke-beta"),
            hub_id="hub-shared-gw",
        )
        self.adapter = BridgeGatewayAdapter(gw_cfg)
        self._adapter_task = asyncio.create_task(self.adapter.run(self._stop))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ev = self.adapter.connected
            if ev is not None and ev.is_set():
                break
            await asyncio.sleep(0.02)
        assert self.adapter.connected is not None and self.adapter.connected.is_set()
        return self

    async def __aexit__(self, *_: object) -> None:
        self._stop.set()
        if self._adapter_task is not None:
            self._adapter_task.cancel()
            await asyncio.gather(self._adapter_task, return_exceptions=True)
        if self.serving is not None:
            await self.serving.close()

    @property
    def state(self) -> gw_server.ServiceRuntime:
        assert self.serving is not None
        runtime: gw_server.ServiceRuntime = self.serving.app[gw_server.STATE]
        return runtime

    def client_cfg(self, principal: str, *, use_conduit: bool = True) -> FederationGatewayConfig:
        return FederationGatewayConfig(
            origin=self.origin,
            slot="bridge",
            path_prefix="/api/v1/bridge",
            ca_file=str(self.ca_path),
            principal=principal,
            proof_key_file=str(self.keys_dir / f"{principal}.pem"),
            conduit_file=str(self.conduit_path) if use_conduit else None,
        )

    async def revoke_caller(self, principal: str) -> None:
        doc = json.loads(self.policy_path.read_text(encoding="utf-8"))
        doc["callers"] = [c for c in doc["callers"] if c["principal"] != principal]
        doc["enrollment"]["mappings"] = [
            m
            for m in doc["enrollment"]["mappings"]
            if not (m["kind"] == "caller" and m["principal"] == principal)
        ]
        doc["manifest"]["revision"] += 1
        self.policy_path.write_text(json.dumps(doc), encoding="utf-8")
        await self.state.reload()


def test_e2e_two_spoke_reflection_rpc_caller_reads_and_stream_over_shared_gateway(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        reflected_on_alpha: list[Any] = []
        reflected_on_beta: list[Any] = []
        rpc_seen: list[RpcRequestFrame] = []

        async def alpha_rpc(frame: RpcRequestFrame) -> RpcResponseFrame:
            rpc_seen.append(frame)
            return RpcResponseFrame(
                rpc_id=frame.rpc_id,
                status_code=200,
                body={"handled_by": "spoke-alpha", "path": frame.path, "body": frame.body},
            )

        async def beta_rpc(frame: RpcRequestFrame) -> RpcResponseFrame:
            return RpcResponseFrame(rpc_id=frame.rpc_id, status_code=200, body={"ok": True})

        async with _SharedGatewayBridgeRig(tmp_path) as rig:
            spoke_a = FederationSpokeClient(
                FederationSpokeConfig(
                    gateway=rig.client_cfg("spoke-alpha-key", use_conduit=True),
                    spoke_id="spoke-alpha",
                    route_host="alpha-host",
                    reflect_fleet_bridges=True,
                ),
                spoke_id="spoke-alpha",
                epoch="ep-alpha-1",
                rpc_handler=alpha_rpc,
                publish_bridge_inventory=True,
                reflect_fleet_bridges=True,
                on_reflection_frame=reflected_on_alpha.append,
            )
            spoke_b = FederationSpokeClient(
                FederationSpokeConfig(
                    gateway=rig.client_cfg("spoke-beta-key", use_conduit=False),
                    spoke_id="spoke-beta",
                    route_host="beta-host",
                    reflect_fleet_bridges=True,
                ),
                spoke_id="spoke-beta",
                epoch="ep-beta-1",
                rpc_handler=beta_rpc,
                publish_bridge_inventory=True,
                reflect_fleet_bridges=True,
                on_reflection_frame=reflected_on_beta.append,
            )
            spoke_a.start()
            spoke_b.start()
            try:
                assert await spoke_a.wait_connected(timeout=8.0)
                assert await spoke_b.wait_connected(timeout=8.0)

                # Publish a large (>64 KiB) snapshot on spoke-alpha and bridge inventory on both.
                large_note = "N" * 80_000
                spoke_a.enqueue_frame(
                    SnapshotFrame(
                        spoke_id="spoke-alpha",
                        epoch="ep-alpha-1",
                        sessions=[
                            {
                                "session_id": "sess-alpha-1",
                                "status": "idle",
                                "worktree_id": "wt-alpha-1",
                                "summary": large_note,
                            }
                        ],
                    )
                )
                pub_a = BridgeInventoryPublication(
                    revision=1,
                    report={"bridges": [{"session_id": "sess-alpha-1", "machine": "alpha-host"}]},
                    sample_elapsed_s=0.1,
                )
                pub_b = BridgeInventoryPublication(
                    revision=1,
                    report={"bridges": [{"session_id": "sess-beta-1", "machine": "beta-host"}]},
                    sample_elapsed_s=0.1,
                )
                spoke_a.enqueue_bridge_inventory(pub_a, sampled_at=time.monotonic())
                spoke_b.enqueue_bridge_inventory(pub_b, sampled_at=time.monotonic())

                # Verify 2-spoke reflection convergence over the shared Gateway WebSocket.
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    has_beta_on_alpha = any(
                        isinstance(f, (FleetReflectionSnapshotFrame, FleetReflectionDeltaFrame))
                        and "spoke-beta" in json.dumps(f.model_dump(mode="json"))
                        for f in reflected_on_alpha
                    )
                    has_alpha_on_beta = any(
                        isinstance(f, (FleetReflectionSnapshotFrame, FleetReflectionDeltaFrame))
                        and "spoke-alpha" in json.dumps(f.model_dump(mode="json"))
                        for f in reflected_on_beta
                    )
                    if has_beta_on_alpha and has_alpha_on_beta:
                        break
                    await asyncio.sleep(0.05)
                assert has_beta_on_alpha and has_alpha_on_beta

                # Caller HTTP reads + headers + RPC + Caller WS /stream via GatewayHubCallerClient.
                caller = GatewayHubCallerClient(rig.client_cfg("bridge-caller", use_conduit=True))
                spokes_resp = await caller.list_spokes()
                assert spokes_resp.status == 200
                spokes_json = spokes_resp.json()
                spoke_ids = {s["spoke_id"] for s in spokes_json["spokes"]}
                assert spoke_ids == {"spoke-alpha", "spoke-beta"}

                bridges_resp = await caller.list_bridges(fleet="true", coverage="true")
                assert bridges_resp.status == 200
                assert bridges_resp.headers.get("x-agent-bridge-hub-epoch")
                assert bridges_resp.headers.get("x-agent-bridge-fleet-cursor") is not None

                # Verify large (>64 KiB) session snapshot survived chunked WS ingress intact.
                sess_resp = await caller.request("GET", "/api/v1/sessions/sess-alpha-1")
                assert sess_resp.status == 200
                assert len(sess_resp.json()["summary"]) == 80_000

                # Bidirectional Hub -> Spoke RPC through Gateway HTTP -> WS -> Spoke -> Gateway.
                rpc_resp = await caller.request(
                    "POST",
                    "/api/v1/sessions/sess-alpha-1/send",
                    json_body={"message": "hello-over-gateway"},
                )
                assert rpc_resp.status == 200
                assert rpc_resp.json()["handled_by"] == "spoke-alpha"
                assert rpc_seen

                # Caller WebSocket /api/v1/federation/stream over shared Gateway.
                async with caller.stream_events(after=0) as stream_ws:
                    raw_evt = await asyncio.wait_for(stream_ws.recv(), timeout=5.0)
                    parsed_evt = json.loads(raw_evt)
                    assert "event" in parsed_evt and "hub_epoch" in parsed_evt

                # Explicit 501 for SSE endpoints (including live-sessions and query edge cases).
                sse_resp = await caller.request("GET", "/api/v1/federation/events")
                assert sse_resp.status == 501
                live_sse_resp = await caller.request(
                    "GET", "/api/v1/live-sessions/live-1/events", query={"before": "10"},
                )
                assert live_sse_resp.status == 501
                not_before_resp = await caller.request(
                    "GET", "/api/v1/sessions/sess-alpha-1/events", query={"not_before": "10"},
                )
                assert not_before_resp.status == 501
                # Percent-encoded `before` key on managed-session events is NOT rejected as SSE.
                from fleet_manager.gateway_service_handler import CallerContext, ServiceRequest

                assert rig.adapter is not None
                encoded_req = ServiceRequest(
                    context=CallerContext(
                        "demo-fleet", "ctrl-gw", "bridge", "bridge-caller", int(time.time()) + 60,
                    ),
                    method="GET",
                    target="/api/v1/sessions/sess-alpha-1/events?%62efore=10",
                    headers=(),
                    body=b"",
                )
                encoded_resp = await rig.adapter.handle_http(encoded_req)
                assert encoded_resp.status == 200

                # Live revocation of spoke-alpha severs spoke-alpha without impacting others.
                await rig.revoke_caller("spoke-alpha-key")
                rev_deadline = time.monotonic() + 5.0
                while time.monotonic() < rev_deadline and spoke_a.connected:
                    await asyncio.sleep(0.05)
                assert not spoke_a.connected
                assert spoke_b.connected
                still_ok = await caller.list_spokes()
                assert still_ok.status == 200
            finally:
                await spoke_a.stop()
                await spoke_b.stop()

    asyncio.run(scenario())


def test_fail_closed_role_separation_and_impersonation_denied(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _SharedGatewayBridgeRig(tmp_path) as rig:
            # 1. Spoke principal cannot call caller HTTP routes (403).
            spoke_as_caller = GatewayHubCallerClient(
                rig.client_cfg("spoke-alpha-key", use_conduit=False),
            )
            resp = await spoke_as_caller.list_bridges(fleet="true")
            assert resp.status == 403

            # 2. Caller principal cannot open spoke WebSocket ingress (HTTP 403 pre-accept).
            ws_exc = importlib.import_module("websockets.exceptions")

            caller_cfg = rig.client_cfg("bridge-caller", use_conduit=False)
            with pytest.raises(ws_exc.InvalidStatus) as exc_info:
                async with open_gateway_websocket(
                    caller_cfg, suffix="/api/v1/federation/ws",
                ):
                    pass
            assert exc_info.value.response.status_code == 403

            # 3. Spoke-alpha principal cannot impersonate spoke-beta in HelloFrame (WS close 4403).
            alpha_cfg = rig.client_cfg("spoke-alpha-key", use_conduit=False)
            async with open_gateway_websocket(
                alpha_cfg, suffix="/api/v1/federation/ws",
            ) as ws:
                impersonating_hello = HelloFrame(
                    spoke_id="spoke-beta",
                    epoch="ep-fake",
                    bridge_version="0.4.1",
                )
                await ws.send(impersonating_hello.model_dump_json())
                with pytest.raises(ws_exc.ConnectionClosed) as closed_exc:
                    await asyncio.wait_for(ws.recv(), timeout=5.0)
                assert closed_exc.value.code == 4403

    asyncio.run(scenario())


def test_gateway_config_validation_service_federation_envelope_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. gateway_auth_only forbids mixing tokens or allow-all.
    with pytest.raises(ValueError, match="gateway_auth_only"):
        FederationHubConfig(
            gateway_auth_only=True,
            caller_token="unused-test-value",  # noqa: S106
        ).validate_auth_ready()

    hub_cfg = FederationHubConfig(gateway_auth_only=True, reflection_spokes=["spoke-alpha"])
    hub_cfg.validate_auth_ready()
    assert not hub_cfg.authorize_caller("any-token")
    assert not hub_cfg.authorize_spoke("any-token", spoke_id="spoke-alpha")
    assert hub_cfg.authorize_spoke_reflection("spoke-alpha", gateway_authorized=True)
    assert not hub_cfg.authorize_spoke_reflection("spoke-alpha", gateway_authorized=False)
    assert not hub_cfg.authorize_spoke_reflection("spoke-beta", gateway_authorized=True)

    # 2. BridgeHubGatewayConfig enforces disjoint caller/spoke principals and reflection subset.
    ca_file = tmp_path / "ca.pem"
    key_file = tmp_path / "bridge.pem"
    ca_file.write_text("dummy", encoding="utf-8")
    key_file.write_text("dummy", encoding="utf-8")
    raw_doc: dict[str, Any] = {
        "schema": GATEWAY_CONFIG_SCHEMA,
        "version": GATEWAY_CONFIG_VERSION,
        "fleet": "demo-fleet",
        "gateway": "ctrl-gw",
        "slot": "bridge",
        "gateway_origin": "https://fleet-gateway:8443",
        "gateway_ca": str(ca_file),
        "proof_key_file": str(key_file),
        "service_principal": "fleet-bridge",
        "caller_principals": ["bridge-caller"],
        "spoke_principals": {"spoke-a": "node-a"},
        "reflection_spokes": ["node-a"],
    }
    parsed = BridgeHubGatewayConfig.parse(raw_doc)
    assert parsed.slot == "bridge"
    with pytest.raises(ValueError, match="disjoint"):
        BridgeHubGatewayConfig.parse({**raw_doc, "caller_principals": ["spoke-a"]})
    with pytest.raises(ValueError, match="not mapped"):
        BridgeHubGatewayConfig.parse({**raw_doc, "reflection_spokes": ["unknown-node"]})

    # 3. Load FederationGatewayConfig from canonical copilot-extensions.service-federation/v1 file.
    env_file = tmp_path / "bridge.json"
    env_file.write_text(
        json.dumps({
            "schema": "copilot-extensions.service-federation",
            "version": 1,
            "domain": "bridge",
            "mode": "federated-central",
            "gateway": {
                "origin": "https://fleet-gateway:8443",
                "ca_file": str(ca_file),
                "slot": "bridge",
                "path_prefix": "/api/v1/bridge",
            },
            "auth": {
                "kind": "machine-proof",
                "principal": "spoke-a",
                "audience": "https://fleet-gateway:8443",
                "resource": "bridge",
                "proof_key_file": str(key_file),
            },
            "on_unavailable": "pause",
        }),
        encoding="utf-8",
    )
    gw_client_cfg = FederationGatewayConfig.from_service_federation_file(env_file)
    assert gw_client_cfg.origin == "https://fleet-gateway:8443"
    assert gw_client_cfg.principal == "spoke-a"

    # 4. agent-bridge config federation CLI accepts Gateway spoke stanza cleanly.
    cfg_dir = tmp_path / "ab-cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg_dir))
    stanza_file = tmp_path / "spoke.yaml"
    stanza_file.write_text(
        yaml.safe_dump({
            "spoke_id": "node-a",
            "gateway_federation_file": str(env_file),
            "reflect_fleet_bridges": True,
        }),
        encoding="utf-8",
    )
    assert update_federation(stanza_file, remove=False, apply=False) == "would-enroll"
    assert update_federation(stanza_file, remove=False, apply=True) == "enrolled"
    assert update_federation(stanza_file, remove=False, apply=True) == "unchanged"
    # Removal must still succeed even if the external envelope was deleted during teardown.
    env_file.unlink()
    assert update_federation(stanza_file, remove=True, apply=True) == "removed"


def test_hub_gateway_adapter_retries_transient_conduit_and_recovers(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _SharedGatewayBridgeRig(tmp_path) as rig:
            # Stop the rig's default adapter so a conduit-backed adapter owns the bridge slot.
            rig._stop.set()
            if rig._adapter_task is not None:
                rig._adapter_task.cancel()
                await asyncio.gather(rig._adapter_task, return_exceptions=True)

            delayed_conduit = tmp_path / "delayed-conduit.json"
            gw_cfg = BridgeHubGatewayConfig(
                fleet="demo-fleet",
                gateway="ctrl-gw",
                slot="bridge",
                gateway_origin=rig.origin,
                gateway_ca=str(rig.ca_path),
                proof_key_file=str(rig.keys_dir / "fleet-bridge.pem"),
                service_principal="fleet-bridge",
                conduit_file=str(delayed_conduit),
                caller_principals=("bridge-caller",),
                spoke_principals={"spoke-alpha-key": "spoke-alpha"},
                reflection_spokes=("spoke-alpha",),
                hub_id="hub-conduit-retry",
            )
            adapter = BridgeGatewayAdapter(gw_cfg)
            stop = asyncio.Event()
            task = asyncio.create_task(adapter.run(stop, retry_delay_s=0.05))
            try:
                # Let at least one retry cycle run while conduit_file does not exist yet.
                await asyncio.sleep(0.15)
                assert not task.done()
                assert adapter.connected is None or not adapter.connected.is_set()

                # Publish forwarder A (distinct loopback port) and verify Hub connects.
                parsed = urlsplit(rig.origin)
                assert parsed.hostname is not None and parsed.port is not None
                srv_a, port_a, writers_a = await _start_tcp_forwarder(
                    parsed.hostname, parsed.port,
                )
                srv_b: asyncio.AbstractServer | None = None
                writers_b: list[asyncio.StreamWriter] = []
                try:
                    _write_conduit(
                        delayed_conduit,
                        origin=rig.origin,
                        host="127.0.0.1",
                        port=port_a,
                        now=time.time(),
                        generation="gen-a",
                    )
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        ev = adapter.connected
                        if ev is not None and ev.is_set():
                            break
                        await asyncio.sleep(0.05)
                    assert adapter.connected is not None and adapter.connected.is_set()
                    caller = GatewayHubCallerClient(
                        rig.client_cfg("bridge-caller", use_conduit=False),
                    )
                    health = await caller.health()
                    assert health.status == 200
                    assert health.json()["hub_id"] == "hub-conduit-retry"

                    # 2. Conduit rollover to a distinct forwarder B while retiring forwarder A.
                    first_channel = rig.state.channels["bridge"]
                    srv_b, port_b, writers_b = await _start_tcp_forwarder(
                        parsed.hostname, parsed.port,
                    )
                    assert port_b != port_a
                    _write_conduit(
                        delayed_conduit,
                        origin=rig.origin,
                        host="127.0.0.1",
                        port=port_b,
                        now=time.time(),
                        generation="gen-b",
                    )
                    srv_a.close()
                    for w in writers_a:
                        w.close()
                    await first_channel.close("conduit-rollover-test")
                    deadline = time.monotonic() + 5.0
                    replacement = None
                    while time.monotonic() < deadline:
                        cur = rig.state.channels.get("bridge")
                        if cur is not None and cur is not first_channel:
                            replacement = cur
                            break
                        await asyncio.sleep(0.05)
                    assert replacement is not None and replacement is not first_channel
                    after_health = await caller.health()
                    assert after_health.status == 200
                    assert after_health.json()["hub_id"] == "hub-conduit-retry"

                    # 3. Overlapping successor Hub displaces first Hub cleanly without ping-pong.
                    successor = BridgeGatewayAdapter(
                        BridgeHubGatewayConfig(
                            fleet="demo-fleet",
                            gateway="ctrl-gw",
                            slot="bridge",
                            gateway_origin=rig.origin,
                            gateway_ca=str(rig.ca_path),
                            proof_key_file=str(rig.keys_dir / "fleet-bridge.pem"),
                            service_principal="fleet-bridge",
                            caller_principals=("bridge-caller",),
                            spoke_principals={"spoke-alpha-key": "spoke-alpha"},
                            reflection_spokes=("spoke-alpha",),
                            hub_id="hub-successor",
                        )
                    )
                    stop2 = asyncio.Event()
                    task2 = asyncio.create_task(successor.run(stop2, retry_delay_s=0.05))
                    try:
                        # First Hub must exit cleanly after being superseded.
                        await asyncio.wait_for(task, timeout=5.0)
                        assert adapter.superseded is True
                        assert not task2.done()
                        succ_health = await caller.health()
                        assert succ_health.status == 200
                        assert succ_health.json()["hub_id"] == "hub-successor"
                    finally:
                        stop2.set()
                        task2.cancel()
                        await asyncio.gather(task2, return_exceptions=True)
                finally:
                    srv_a.close()
                    for w in writers_a:
                        w.close()
                    if srv_b is not None:
                        srv_b.close()
                    for w in writers_b:
                        w.close()
            finally:
                stop.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            # 3. Permanent startup error (invalid proof key) fails fast without retrying.
            bad_key = tmp_path / "bad.pem"
            bad_key.write_text("not-a-valid-pem", encoding="utf-8")
            bad_adapter = BridgeGatewayAdapter(
                BridgeHubGatewayConfig(
                    fleet="demo-fleet",
                    gateway="ctrl-gw",
                    slot="bridge",
                    gateway_origin=rig.origin,
                    gateway_ca=str(rig.ca_path),
                    proof_key_file=str(bad_key),
                    service_principal="fleet-bridge",
                    caller_principals=("bridge-caller",),
                    spoke_principals={"spoke-alpha-key": "spoke-alpha"},
                    reflection_spokes=("spoke-alpha",),
                    hub_id="hub-bad-key",
                )
            )
            with pytest.raises(ValueError):
                await asyncio.wait_for(bad_adapter.run(asyncio.Event()), timeout=2.0)

            # 4. GatewayHubCallerClient disables aiohttp automatic replay on signed PUT/DELETE.
            aiohttp_mod = importlib.import_module("aiohttp")
            seen_retry_flags: list[bool] = []
            orig_cls = aiohttp_mod.ClientSession

            def _make_observed_session(*args: Any, **kwargs: Any) -> Any:
                sess = orig_cls(*args, **kwargs)
                orig_req = sess.request

                def _obs_req(*r_args: Any, **r_kwargs: Any) -> Any:
                    seen_retry_flags.append(bool(getattr(sess, "_retry_connection", True)))
                    return orig_req(*r_args, **r_kwargs)

                sess.request = _obs_req
                return sess

            orig_import = importlib.import_module

            def _patched_import(name: str, *args: Any, **kwargs: Any) -> Any:
                mod = orig_import(name, *args, **kwargs)
                if name == "aiohttp":
                    from types import SimpleNamespace

                    return SimpleNamespace(
                        ClientSession=_make_observed_session,
                        DummyCookieJar=mod.DummyCookieJar,
                        ClientTimeout=mod.ClientTimeout,
                        TCPConnector=mod.TCPConnector,
                    )
                return mod

            monkeypatch = pytest.MonkeyPatch()
            try:
                monkeypatch.setattr(importlib, "import_module", _patched_import)
                caller_obs = GatewayHubCallerClient(
                    rig.client_cfg("bridge-caller", use_conduit=False),
                )
                await caller_obs.request("DELETE", "/api/v1/sessions/missing-sess")
                assert seen_retry_flags and all(flag is False for flag in seen_retry_flags)
            finally:
                monkeypatch.undo()

    asyncio.run(scenario())


def test_default_runtime_dependencies_include_shared_gateway_client() -> None:
    """Default installed agent-bridge runtimes ship self-contained Gateway client deps."""
    import sys

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    for required in ("aiohttp", "cryptography", "joserfc"):
        assert any(dep.startswith(required) for dep in deps), (
            f"{required} missing from default dependencies: {deps}"
        )
    assert not any(dep.startswith("fleet-manager") for dep in deps), (
        "standalone application fleet-manager must remain in optional-dependencies.fleet"
    )
    fleet_extra = data["project"]["optional-dependencies"]["fleet"]
    assert any(dep.startswith("fleet-manager[service-gateway]") for dep in fleet_extra)
    sources = data["tool"]["copilot-extensions"]["application-sources"]
    assert sources.get("fleet-manager") == "standalone:fleet-manager"


def test_gateway_client_primitives_work_without_fleet_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proof signing, conduit routing, and private-file reads must not import fleet_manager."""
    import os
    import ssl
    import subprocess
    import sys

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from agent_bridge.federation_gateway_client import (
        FederationGatewayConfig,
        _aiohttp_connector,
        sign_machine_headers,
    )

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    key_path = tmp_path / "spoke-key.pem"
    key_path.write_bytes(pem)
    if os.name == "nt":
        user = os.environ.get("USERNAME", "")
        subprocess.run(
            ["icacls", str(key_path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
            check=True,
            capture_output=True,
        )
    else:
        os.chmod(key_path, 0o600)

    ca_path = tmp_path / "ca.pem"
    ca_path.write_text("placeholder", encoding="utf-8")
    conduit_path = tmp_path / "conduit.json"
    _write_conduit(
        conduit_path,
        origin="https://fleet-gateway:8443",
        host="127.0.0.1",
        port=18443,
        now=time.time(),
    )

    cfg = FederationGatewayConfig(
        origin="https://fleet-gateway:8443",
        slot="bridge",
        path_prefix="/api/v1/bridge",
        ca_file=str(ca_path),
        conduit_file=str(conduit_path),
        principal="spoke-no-fm",
        proof_key_file=str(key_path),
    )

    class _BlockFleetManager:
        def find_spec(self, fullname: str, *_args: Any, **_kwargs: Any) -> None:
            if fullname == "fleet_manager" or fullname.startswith("fleet_manager."):
                raise ModuleNotFoundError("fleet_manager blocked by regression test")
            return None

    for mod_name in [
        name for name in list(sys.modules)
        if name == "fleet_manager" or name.startswith("fleet_manager.")
    ]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setattr(sys, "meta_path", [_BlockFleetManager(), *sys.meta_path])

    headers = sign_machine_headers(
        cfg,
        method="GET",
        target_uri="https://fleet-gateway:8443/api/v1/bridge/health",
        nonce="test-nonce-123",
    )
    assert headers["Authorization"] == "Fleet-Machine spoke-no-fm"
    assert headers["Fleet-Machine-Proof"].count(".") == 2

    async def _check_connector() -> None:
        connector = _aiohttp_connector(cfg, ssl.create_default_context())
        try:
            resolved = await connector._resolve_host("fleet-gateway", 8443)
            assert resolved[0]["host"] == "127.0.0.1"
            assert resolved[0]["port"] == 18443
            with pytest.raises(OSError, match="gateway-connect-route-target-denied"):
                await connector._resolve_host("other-host", 8443)
        finally:
            await connector.close()

    asyncio.run(_check_connector())


def test_private_file_reader_enforces_owner_only_acl(tmp_path: Path) -> None:
    import os
    import subprocess

    from agent_bridge.federation_hub_gateway import _read_private_file

    priv_file = tmp_path / "owner-private.pem"
    if os.name == "nt":
        ps_mod = importlib.import_module("fleet_manager.private_state")
        fd = ps_mod.create_private_file(priv_file)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"private-key-material")
    else:
        priv_file.write_bytes(b"private-key-material")
        os.chmod(priv_file, 0o600)

    assert _read_private_file(priv_file, limit=1024) == b"private-key-material"

    shared_file = tmp_path / "shared-acl.pem"
    shared_file.write_bytes(b"shared-key-material")
    if os.name == "nt":
        subprocess.run(
            ["icacls", str(shared_file), "/grant:r", "*S-1-5-32-545:(R)"],
            check=True,
            capture_output=True,
        )
    else:
        os.chmod(shared_file, 0o644)

    with pytest.raises(ValueError, match="owner-private"):
        _read_private_file(shared_file, limit=1024)
