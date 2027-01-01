"""Real-TLS WebSocket tunneling, backpressure, revocation isolation, and additive policy tests."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fleet_manager import gateway_service_server as server
from fleet_manager import gateway_service_ws as ws_mod
from fleet_manager.gateway_bootstrap import (
    BRIDGE_SLOT_TEMPLATE,
    add_slot_to_policy,
    init_gateway_bundle,
)
from fleet_manager.gateway_service_channel import RESPONSE_BYTES, TransportError
from fleet_manager.gateway_service_connector import ServiceConnector, verified_tls
from fleet_manager.gateway_service_context import parse_context
from fleet_manager.gateway_service_handler import (
    BoundedServiceResponse,
    HandlerBinding,
    ServiceRequest,
    ServiceResponse,
)
from fleet_manager.gateway_service_listener import Listener
from fleet_manager.gateway_service_ws import (
    ReassemblyBudget,
    ReassemblyBuffer,
    WebSocketSession,
)
from fleet_manager.machine_identity import machine_headers, make_machine_proof
from fleet_manager.planning import PlanError
from joserfc.jwk import ECKey


def _load_ec_jwk(pem_path: Path) -> Any:
    private_key = serialization.load_pem_private_key(pem_path.read_bytes(), password=None)
    assert isinstance(private_key, ec.EllipticCurvePrivateKey)
    return ECKey.import_key(private_key)


class _MachineGatewayRig:
    """Real TLS Gateway running machine-key-v1 with an additive bridge WebSocket slot."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "gw"
        self.now = int(time.time())
        self.bundle = init_gateway_bundle(
            output_dir=self.root,
            fleet="test-fleet",
            gateway="test-gw",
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
        self.addition = add_slot_to_policy(
            policy_path=self.policy_path,
            keys_dir=self.keys_dir,
            slot=BRIDGE_SLOT_TEMPLATE,
            callers=[
                ("bridge-caller", ("GET", "POST")),
                ("spoke-a", ("GET", "POST")),
                ("spoke-b", ("GET", "POST")),
            ],
            now_epoch=self.now + 1,
        )
        self.serving: server.Serving | None = None
        self.origin = ""
        self._connectors: list[tuple[ServiceConnector, asyncio.Event, asyncio.Task[None]]] = []

    async def __aenter__(self) -> _MachineGatewayRig:  # noqa: PYI034
        listener = Listener(
            fleet="test-fleet",
            gateway="test-gw",
            host="127.0.0.1",
            port=0,
            origin="https://127.0.0.1:0",
            certificate=str(self.root / "tls" / "server-cert.pem"),
            key=str(self.root / "tls" / "server-key.pem"),
            remote=False,
        )
        self.serving = await server.start(
            listener,
            self.policy_path,
            reload_interval=0.1,
            clock=lambda: int(time.time()),
        )
        self.origin = self.serving.origin
        # Align policy audience to actual ephemeral test port.
        doc = json.loads(self.policy_path.read_text(encoding="utf-8"))
        doc["identity"]["audience"] = self.origin
        doc["manifest"]["revision"] += 1
        self.policy_path.write_text(json.dumps(doc), encoding="utf-8")
        await self.state.reload()
        return self

    async def __aexit__(self, *_: object) -> None:
        for _conn, stop, task in self._connectors:
            stop.set()
            task.cancel()
        if self._connectors:
            await asyncio.gather(*(t for _, _, t in self._connectors), return_exceptions=True)
        if self.serving is not None:
            await self.serving.close()

    @property
    def state(self) -> server.ServiceRuntime:
        assert self.serving is not None
        return self.serving.app[server.STATE]

    def key(self, principal: str) -> Any:
        return _load_ec_jwk(self.keys_dir / f"{principal}.pem")

    async def attach(
        self,
        slot: str,
        principal: str,
        handler: HandlerBinding,
    ) -> ServiceConnector:
        connector = ServiceConnector(
            slot=slot,
            gateway_origin=self.origin,
            proof_key=self.key(principal),
            gateway_ca=str(self.ca_path),
            handler=handler,
            machine_principal=principal,
            machine_audience=self.origin,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(connector.run(stop))
        self._connectors.append((connector, stop, task))
        await asyncio.wait_for(connector.connected.wait(), 5)
        return connector

    async def auth_headers(
        self,
        session: aiohttp.ClientSession,
        *,
        principal: str,
        slot: str,
        method: str,
        path_and_query: str,
        body: bytes = b"",
    ) -> dict[str, str]:
        async with session.get(
            self.origin + "/_fleet/machine-challenge",
            ssl=verified_tls(str(self.ca_path)),
        ) as resp:
            assert resp.status == 200
            nonce = (await resp.json())["nonce"]
        proof = make_machine_proof(
            self.key(principal),
            principal=principal,
            audience=self.origin,
            kind="caller",
            resource=slot,
            method=method,
            target_uri=self.origin + path_and_query,
            nonce=nonce,
            body=body,
        )
        return machine_headers(principal, proof)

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


def test_real_tls_ws_4mib_bidirectional_custom_close_and_bridge_headers(tmp_path: Path) -> None:
    async def scenario() -> None:
        async def http_handler(req: ServiceRequest) -> ServiceResponse | BoundedServiceResponse:
            return BoundedServiceResponse(
                status=200,
                headers=(
                    ("content-type", "application/json"),
                    ("x-agent-bridge-hub-epoch", "ep-123"),
                    ("x-agent-bridge-fleet-cursor", "42"),
                    ("x-agent-bridge-continuity", "cont-1"),
                ),
                body=json.dumps({
                    "principal": req.context.principal,
                    "target": req.target,
                }).encode("utf-8"),
            )

        async def ws_handler(session: WebSocketSession) -> None:
            if session.target == "/deny":
                await session.reject(403, "authorization-denied")
                return
            await session.accept()
            await session.send_text(f"hello:{session.context.principal}:{session.target}")
            while True:
                msg = await session.receive()
                if msg is None:
                    return
                opcode, data = msg
                if opcode == "text":
                    text = data.decode("utf-8")
                    if text == "close-4409":
                        await session.close(4409, "superseded")
                        return
                    await session.send_text(text)
                else:
                    await session.send_bytes(data)

        binding = HandlerBinding(
            "test-fleet",
            "test-gw",
            http_handler,
            response_limit=RESPONSE_BYTES,
            websocket_handle=ws_handler,
        )
        async with _MachineGatewayRig(tmp_path) as rig:
            await rig.attach("bridge", "fleet-bridge", binding)
            tls = verified_tls(str(rig.ca_path))
            async with aiohttp.ClientSession(trust_env=False) as client:
                # 1. HTTP round-trip preserves Bridge headers and verified principal.
                hdrs = await rig.auth_headers(
                    client,
                    principal="bridge-caller",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/api/v1/bridges?fleet=true",
                )
                async with client.get(
                    rig.origin + "/api/v1/bridge/api/v1/bridges?fleet=true",
                    headers=hdrs,
                    ssl=tls,
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers["X-Agent-Bridge-Hub-Epoch"] == "ep-123"
                    assert resp.headers["X-Agent-Bridge-Fleet-Cursor"] == "42"
                    assert resp.headers["X-Agent-Bridge-Continuity"] == "cont-1"
                    body = await resp.json()
                    assert body == {
                        "principal": "bridge-caller",
                        "target": "/api/v1/bridges?fleet=true",
                    }

                # 2. Pre-accept handler rejection returns HTTP 403 before 101.
                deny_hdrs = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/deny",
                )
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                    async with client.ws_connect(
                        rig.origin + "/api/v1/bridge/deny",
                        headers=deny_hdrs,
                        ssl=tls,
                    ):
                        pass
                assert exc_info.value.status == 403

                # 3. 4 MiB bidirectional text + binary transfer and custom close code 4409.
                ws_hdrs = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/api/v1/federation/ws",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/api/v1/federation/ws",
                    headers=ws_hdrs,
                    ssl=tls,
                    max_msg_size=4 * 1024 * 1024 + 1,
                    compress=0,
                ) as ws:
                    first = await ws.receive_str()
                    assert first == "hello:spoke-a:/api/v1/federation/ws"

                    big_text = "A" * (4 * 1024 * 1024)
                    await ws.send_str(big_text)
                    echoed_text = await ws.receive_str()
                    assert len(echoed_text) == len(big_text)
                    assert echoed_text == big_text

                    big_bin = bytes(range(256)) * (4 * 1024)  # 1 MiB binary
                    await ws.send_bytes(big_bin)
                    echoed_bin = await ws.receive_bytes()
                    assert echoed_bin == big_bin

                    await ws.send_str("close-4409")
                    close_msg = await ws.receive()
                    assert close_msg.type == aiohttp.WSMsgType.CLOSE
                    assert close_msg.data == 4409

            assert rig.state.active_ws == 0
            assert rig.state.opening_ws == 0

    asyncio.run(scenario())


def test_ws_survives_past_http_deadline_and_revocation_is_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "DEADLINE", 0.3)

    async def scenario() -> None:
        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()
            while True:
                msg = await session.receive()
                if msg is None:
                    return
                _, data = msg
                await session.send_text(f"echo:{data.decode('utf-8')}")

        binding = HandlerBinding("test-fleet", "test-gw", http_handler, websocket_handle=ws_handler)
        async with _MachineGatewayRig(tmp_path) as rig:
            await rig.attach("bridge", "fleet-bridge", binding)
            tls = verified_tls(str(rig.ca_path))
            async with aiohttp.ClientSession(trust_env=False) as client:
                hdr_a = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/api/v1/federation/ws",
                )
                hdr_b = await rig.auth_headers(
                    client,
                    principal="spoke-b",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/api/v1/federation/ws",
                )
                async with (
                    client.ws_connect(
                        rig.origin + "/api/v1/bridge/api/v1/federation/ws",
                        headers=hdr_a,
                        ssl=tls,
                        compress=0,
                    ) as ws_a,
                    client.ws_connect(
                        rig.origin + "/api/v1/bridge/api/v1/federation/ws",
                        headers=hdr_b,
                        ssl=tls,
                        compress=0,
                    ) as ws_b,
                ):
                    # Survives well beyond the shortened 0.3s HTTP DEADLINE.
                    await asyncio.sleep(0.55)
                    await ws_a.send_str("ping-a")
                    assert await ws_a.receive_str() == "echo:ping-a"
                    await ws_b.send_str("ping-b")
                    assert await ws_b.receive_str() == "echo:ping-b"

                    # Revoke ONLY spoke-a; spoke-b and HTTP stay completely healthy.
                    await rig.revoke_caller("spoke-a")
                    closed_a = await asyncio.wait_for(ws_a.receive(), 3)
                    assert closed_a.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                    )
                    if closed_a.type == aiohttp.WSMsgType.CLOSE:
                        assert closed_a.data == 1008

                    await ws_b.send_str("still-alive")
                    assert await ws_b.receive_str() == "echo:still-alive"

                    http_hdr = await rig.auth_headers(
                        client,
                        principal="bridge-caller",
                        slot="bridge",
                        method="GET",
                        path_and_query="/api/v1/bridge/health",
                    )
                    async with client.get(
                        rig.origin + "/api/v1/bridge/health",
                        headers=http_hdr,
                        ssl=tls,
                    ) as resp:
                        assert resp.status == 200

    asyncio.run(scenario())


def test_non_ws_slot_rejects_upgrade_and_profile_compatibility(tmp_path: Path) -> None:
    async def scenario() -> None:
        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()

        async with _MachineGatewayRig(tmp_path) as rig:
            # 1. WS-profile connector refused on non-websocket slot ("dispatch").
            bad_connector = ServiceConnector(
                slot="dispatch",
                gateway_origin=rig.origin,
                proof_key=rig.key("fleet-dispatch"),
                gateway_ca=str(rig.ca_path),
                handler=HandlerBinding(
                    "test-fleet", "test-gw", http_handler, websocket_handle=ws_handler,
                ),
                machine_principal="fleet-dispatch",
                machine_audience=rig.origin,
            )
            with pytest.raises(TransportError, match="gateway-admission-refused"):
                await bad_connector.connect_once()

            # 2. Legacy HTTP-only connector attaches to bridge slot; HTTP works, WS refuses 503.
            await rig.attach(
                "bridge",
                "fleet-bridge",
                HandlerBinding("test-fleet", "test-gw", http_handler),
            )
            tls = verified_tls(str(rig.ca_path))
            async with aiohttp.ClientSession(trust_env=False) as client:
                http_hdr = await rig.auth_headers(
                    client,
                    principal="bridge-caller",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/health",
                )
                async with client.get(
                    rig.origin + "/api/v1/bridge/health", headers=http_hdr, ssl=tls,
                ) as resp:
                    assert resp.status == 200

                ws_hdr = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/api/v1/federation/ws",
                )
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
                    async with client.ws_connect(
                        rig.origin + "/api/v1/bridge/api/v1/federation/ws",
                        headers=ws_hdr,
                        ssl=tls,
                    ):
                        pass
                assert exc_info.value.status == 503

                # 3. Non-WS slot ("dispatch") refuses Upgrade with 400 unsupported-upgrade.
                disp_hdr = await rig.auth_headers(
                    client,
                    principal="fleet-client",
                    slot="dispatch",
                    method="GET",
                    path_and_query="/api/v1/dispatch/tasks",
                )
                with pytest.raises(aiohttp.WSServerHandshakeError) as disp_exc:
                    async with client.ws_connect(
                        rig.origin + "/api/v1/dispatch/tasks",
                        headers=disp_hdr,
                        ssl=tls,
                    ):
                        pass
                assert disp_exc.value.status == 400

    asyncio.run(scenario())


def test_stalled_ws_tunnel_closes_without_blocking_http_or_healthy_ws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ws_mod, "WS_STALL_TIMEOUT", 0.3)

    async def scenario() -> None:
        stall_error_code: list[str] = []
        stalled_timeout = asyncio.Event()

        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()
            if session.target == "/flood":
                try:
                    # Push enough multi-chunk frames to saturate WS_WINDOW and trigger ws-stalled.
                    payload = "X" * (16384 * 20)
                    for _ in range(10):
                        await session.send_text(payload)
                except TransportError as exc:
                    stall_error_code.append(exc.code)
                    if exc.code == "ws-stalled":
                        stalled_timeout.set()
                return
            while True:
                msg = await session.receive()
                if msg is None:
                    return
                await session.send_text("ok:" + msg[1].decode("utf-8"))

        binding = HandlerBinding("test-fleet", "test-gw", http_handler, websocket_handle=ws_handler)
        async with _MachineGatewayRig(tmp_path) as rig:
            await rig.attach("bridge", "fleet-bridge", binding)
            tls = verified_tls(str(rig.ca_path))
            async with aiohttp.ClientSession(trust_env=False) as client:
                hdr_ok = await rig.auth_headers(
                    client,
                    principal="spoke-b",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/healthy",
                )
                hdr_flood = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/flood",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/healthy", headers=hdr_ok, ssl=tls, compress=0,
                ) as ws_ok:
                    # Block server -> client writes deterministically by withholding ws_ack on the
                    # Gateway tunnel, simulating a completely stalled downstream peer while ws_ok
                    # and HTTP keep flowing.
                    orig_send_nowait = ws_mod.ChannelWriter.send_nowait

                    def drop_flood_acks(
                        self_writer: ws_mod.ChannelWriter,
                        value: dict[str, Any],
                        *,
                        high_priority: bool = True,
                    ) -> None:
                        if value.get("type") == "ws_ack":
                            tid = value.get("id")
                            chan = rig.state.channels.get("bridge")
                            if (
                                chan is not None
                                and isinstance(tid, str)
                                and tid in chan.websockets
                                and chan.websockets[tid].path.endswith("/flood")
                            ):
                                return
                        orig_send_nowait(self_writer, value, high_priority=high_priority)

                    monkeypatch.setattr(ws_mod.ChannelWriter, "send_nowait", drop_flood_acks)
                    ws_flood = await client.ws_connect(
                        rig.origin + "/api/v1/bridge/flood",
                        headers=hdr_flood,
                        ssl=tls,
                        compress=0,
                    )
                    try:
                        # Stall timeout MUST fire BEFORE ws_flood is closed.
                        await asyncio.wait_for(stalled_timeout.wait(), 3.0)
                        assert stall_error_code == ["ws-stalled"]
                        # Healthy WS and HTTP remain completely unblocked.
                        for i in range(5):
                            await ws_ok.send_str(f"m{i}")
                            assert await asyncio.wait_for(ws_ok.receive_str(), 2) == f"ok:m{i}"
                            http_hdr = await rig.auth_headers(
                                client,
                                principal="bridge-caller",
                                slot="bridge",
                                method="GET",
                                path_and_query="/api/v1/bridge/health",
                            )
                            async with client.get(
                                rig.origin + "/api/v1/bridge/health",
                                headers=http_hdr,
                                ssl=tls,
                            ) as resp:
                                assert resp.status == 200
                    finally:
                        await ws_flood.close()

    asyncio.run(scenario())


def test_capacity_rejection_orderly_close_blocked_handler_and_concurrent_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ws_mod, "CHANNEL_WEBSOCKETS", 1)
    monkeypatch.setattr(ws_mod, "WS_CLOSE_DRAIN_TIMEOUT", 0.25)

    async def scenario() -> None:
        blocked_cancelled = asyncio.Event()
        client_final_received: list[str] = []

        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()
            if session.target == "/burst-close":
                await session.send_text("final-before-close")
                await session.close(4409, "done")
                return
            if session.target == "/blocked":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    blocked_cancelled.set()
                    raise
            if session.target == "/concurrent":
                big_a = "A" * 40000
                big_b = "B" * 40000
                big_bin = b"\x7f" * 40000
                await asyncio.gather(
                    session.send_text(big_a),
                    session.send_text(big_b),
                    session.send_bytes(big_bin),
                )
                await session.close(1000, "all-sent")
                return
            while True:
                msg = await session.receive()
                if msg is None:
                    return
                client_final_received.append(msg[1].decode("utf-8"))

        binding = HandlerBinding("test-fleet", "test-gw", http_handler, websocket_handle=ws_handler)
        async with _MachineGatewayRig(tmp_path) as rig:
            connector = await rig.attach("bridge", "fleet-bridge", binding)
            tls = verified_tls(str(rig.ca_path))
            async with aiohttp.ClientSession(trust_env=False) as client:
                # 1. Capacity rejection (429) must NOT disconnect shared channel or incumbent WS/HTTP.
                hdr_1 = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/drain",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/drain", headers=hdr_1, ssl=tls, compress=0,
                ) as ws_1:
                    hdr_2 = await rig.auth_headers(
                        client,
                        principal="spoke-b",
                        slot="bridge",
                        method="GET",
                        path_and_query="/api/v1/bridge/drain",
                    )
                    with pytest.raises(aiohttp.WSServerHandshakeError) as cap_exc:
                        async with client.ws_connect(
                            rig.origin + "/api/v1/bridge/drain",
                            headers=hdr_2,
                            ssl=tls,
                            compress=0,
                        ):
                            pass
                    assert cap_exc.value.status == 429
                    # Channel & incumbent WS & HTTP remain completely healthy!
                    assert connector.connected.is_set()
                    await ws_1.send_str("final-from-client")
                    await ws_1.close(code=1000)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not client_final_received:
                    await asyncio.sleep(0.02)
                assert client_final_received == ["final-from-client"]

                # 2. Orderly accept -> send_text -> close(4409) delivers final message and code.
                hdr_burst = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/burst-close",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/burst-close",
                    headers=hdr_burst,
                    ssl=tls,
                    compress=0,
                ) as ws_burst:
                    assert await ws_burst.receive_str() == "final-before-close"
                    close_msg = await ws_burst.receive()
                    assert close_msg.type == aiohttp.WSMsgType.CLOSE
                    assert close_msg.data == 4409

                # 3. Handler blocked outside receive() is cancelled and retired on remote close.
                hdr_blk = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/blocked",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/blocked", headers=hdr_blk, ssl=tls, compress=0,
                ) as ws_blk:
                    await ws_blk.close(code=1000)
                await asyncio.wait_for(blocked_cancelled.wait(), 3.0)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and connector.active_ws:
                    await asyncio.sleep(0.02)
                assert not connector.active_ws

                # 4. Concurrent multi-chunk send_text + send_bytes do not interleave or corrupt.
                hdr_conc = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/concurrent",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/concurrent",
                    headers=hdr_conc,
                    ssl=tls,
                    compress=0,
                ) as ws_conc:
                    seen_text: set[str] = set()
                    seen_bin: list[bytes] = []
                    async for msg in ws_conc:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            seen_text.add(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            seen_bin.append(bytes(msg.data))
                        elif msg.type == aiohttp.WSMsgType.CLOSE:
                            break
                    assert seen_text == {"A" * 40000, "B" * 40000}
                    assert seen_bin == [b"\x7f" * 40000]

    asyncio.run(scenario())


def test_global_reassembly_budget_is_shared_across_multiple_slots(tmp_path: Path) -> None:
    async def scenario() -> None:
        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()
            await asyncio.Event().wait()

        from fleet_manager.gateway_bootstrap import GatewaySlotTemplate

        extra_slot = GatewaySlotTemplate(
            name="bridge-two",
            role="bridge-two",
            principal="fleet-bridge-two",
            prefix="/api/v1/bridge-two",
            methods=("GET", "POST"),
            capabilities=("http", "websocket"),
        )
        async with _MachineGatewayRig(tmp_path) as rig:
            add_slot_to_policy(
                policy_path=rig.policy_path,
                keys_dir=rig.keys_dir,
                slot=extra_slot,
                callers=[("spoke-two", ("GET", "POST"))],
                now_epoch=rig.now + 5,
            )
            await rig.state.reload()
            binding = HandlerBinding(
                "test-fleet", "test-gw", http_handler, websocket_handle=ws_handler,
            )
            await rig.attach("bridge", "fleet-bridge", binding)
            await rig.attach("bridge-two", "fleet-bridge-two", binding)
            ch1 = rig.state.channels["bridge"]
            ch2 = rig.state.channels["bridge-two"]
            assert ch1.ws_budget is rig.state.ws_budget
            assert ch2.ws_budget is rig.state.ws_budget
            # Simultaneous partial messages on two real attached slots share rig.state.ws_budget.
            import base64

            rig.state.ws_budget.limit = 24576
            chunk_16k = base64.b64encode(b"z" * 16384).decode("ascii")
            buf_slot1 = ReassemblyBuffer(ch1.ws_budget)
            buf_slot2 = ReassemblyBuffer(ch2.ws_budget)
            assert buf_slot1.feed({
                "type": "ws_data", "id": "a" * 48, "seq": 1,
                "opcode": "binary", "data": chunk_16k, "fin": False,
            }) is None
            assert rig.state.ws_budget.used == 16384
            with pytest.raises(TransportError, match="ws-reassembly-limit"):
                buf_slot2.feed({
                    "type": "ws_data", "id": "b" * 48, "seq": 1,
                    "opcode": "binary", "data": chunk_16k, "fin": False,
                })
            buf_slot1.clear()
            assert rig.state.ws_budget.used == 0

    asyncio.run(scenario())


def test_review_fixes_client_close_handler_cancel_partial_abort_and_writer_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ws_mod, "WS_STALL_TIMEOUT", 0.25)
    monkeypatch.setattr(ws_mod, "WS_CLOSE_DRAIN_TIMEOUT", 0.5)

    async def scenario() -> None:
        observed_client_close: list[tuple[int, str]] = []
        cancel_target_task: list[asyncio.Task[None]] = []
        cancel_ready = asyncio.Event()
        partial_abort_error: list[str] = []

        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()
            if session.target == "/client-close":
                msg = await session.receive()
                assert msg is None
                observed_client_close.append((session.close_code, session.close_reason))
                return
            if session.target == "/cancel-me":
                current = asyncio.current_task()
                assert current is not None
                cancel_target_task.append(current)
                cancel_ready.set()
                await asyncio.Event().wait()
            if session.target == "/partial-abort":
                chunk_two_blocked = asyncio.Event()
                orig_send = session._writer.send
                ws_data_seen = 0

                async def _block_second_chunk(
                    value: dict[str, Any],
                    *,
                    high_priority: bool = True,
                    timeout: float | None = None,
                    on_dequeue: Any = None,
                ) -> None:
                    nonlocal ws_data_seen
                    if value.get("type") == "ws_data" and value.get("id") == session.id:
                        ws_data_seen += 1
                        if ws_data_seen == 2:
                            chunk_two_blocked.set()
                            await asyncio.Event().wait()
                    await orig_send(
                        value,
                        high_priority=high_priority,
                        timeout=timeout,
                        on_dequeue=on_dequeue,
                    )

                session._writer.send = _block_second_chunk  # type: ignore[method-assign]
                try:
                    send_task = asyncio.create_task(session.send_text("Q" * (16384 * 4)))
                    await asyncio.wait_for(chunk_two_blocked.wait(), 3.0)
                    send_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await send_task
                finally:
                    session._writer.send = orig_send  # type: ignore[method-assign]
                try:
                    await session.send_text("after-cancel")
                except TransportError as exc:
                    partial_abort_error.append(exc.code)
                return
            if session.target == "/idle":
                # Stay idle longer than WS_STALL_TIMEOUT; idle sockets must remain alive.
                msg = await session.receive()
                if msg is not None:
                    await session.send_text("alive:" + msg[1].decode("utf-8"))
                return

        binding = HandlerBinding("test-fleet", "test-gw", http_handler, websocket_handle=ws_handler)
        async with _MachineGatewayRig(tmp_path) as rig:
            connector = await rig.attach("bridge", "fleet-bridge", binding)
            tls = verified_tls(str(rig.ca_path))
            async with aiohttp.ClientSession(trust_env=False) as client:
                # 1. Client-originated custom close code + reason preserved verbatim.
                hdr_cc = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/client-close",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/client-close",
                    headers=hdr_cc,
                    ssl=tls,
                    compress=0,
                ) as ws_cc:
                    await ws_cc.close(code=4409, message=b"client-bye")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not observed_client_close:
                    await asyncio.sleep(0.02)
                assert observed_client_close == [(4409, "client-bye")]

                # 2. Handler task cancelled while channel stays connected notifies Gateway cleanly.
                hdr_can = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/cancel-me",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/cancel-me",
                    headers=hdr_can,
                    ssl=tls,
                    compress=0,
                ) as ws_can:
                    await asyncio.wait_for(cancel_ready.wait(), 3.0)
                    cancel_target_task[0].cancel()
                    close_frame = await asyncio.wait_for(ws_can.receive(), 3.0)
                    assert close_frame.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                    )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and rig.state.active_ws != 0:
                    await asyncio.sleep(0.02)
                assert rig.state.active_ws == 0
                assert connector.connected.is_set()

                # 3. Idle socket stays open past WS_STALL_TIMEOUT.
                hdr_idle = await rig.auth_headers(
                    client,
                    principal="spoke-b",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/idle",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/idle",
                    headers=hdr_idle,
                    ssl=tls,
                    compress=0,
                ) as ws_idle:
                    await asyncio.sleep(0.4)
                    await ws_idle.send_str("ping")
                    assert await asyncio.wait_for(ws_idle.receive_str(), 2.0) == "alive:ping"

                # 4. Cancelled multi-chunk send aborts tunnel instead of concatenating next send.
                hdr_pa = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/partial-abort",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/partial-abort",
                    headers=hdr_pa,
                    ssl=tls,
                    compress=0,
                ) as ws_pa:
                    async for msg in ws_pa:
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            break
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not partial_abort_error:
                    await asyncio.sleep(0.02)
                assert partial_abort_error == ["request-disconnected"]

    asyncio.run(scenario())


def test_connector_capacity_rejection_writer_close_and_partial_receive_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    async def scenario() -> None:
        # 1. ChannelWriter closes underlying socket on write failure and bounds low-priority wait.
        closed_codes: list[int] = []

        class _FailingSocket:
            async def send_str(self, raw: str) -> None:
                raise OSError("broken pipe")

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                closed_codes.append(code)
                return True

        writer = ws_mod.ChannelWriter(_FailingSocket())
        with pytest.raises(OSError):
            await writer.send({"type": "ping"})
        await asyncio.sleep(0.02)
        assert closed_codes == [1011]

        # 2. Low-priority queue wait times out cleanly and removes expired entry.
        block_first = asyncio.Event()

        class _SlowSocket:
            async def send_str(self, raw: str) -> None:
                await block_first.wait()

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                return True

        slow_writer = ws_mod.ChannelWriter(_SlowSocket())
        high_task = asyncio.create_task(slow_writer.send({"type": "h"}, high_priority=True))
        await asyncio.sleep(0.01)
        with pytest.raises(TransportError, match="ws-stalled"):
            await slow_writer.send({"type": "l"}, high_priority=False, timeout=0.05)
        assert not slow_writer._low
        block_first.set()
        await high_task
        await slow_writer.close()

        # 3. Partial receive timeout expires stalled incomplete message and frees shared budget.
        monkeypatch.setattr(ws_mod, "WS_STALL_TIMEOUT", 0.15)
        budget = ReassemblyBudget(limit=65536)
        sent_frames: list[dict[str, Any]] = []

        class _CaptureSocket:
            async def send_str(self, raw: str) -> None:
                sent_frames.append(json.loads(raw))

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                return True

        cap_writer = ws_mod.ChannelWriter(_CaptureSocket())
        from fleet_manager.gateway_service_handler import CallerContext

        sess = WebSocketSession(
            tunnel_id="c" * 48,
            context=CallerContext("f", "g", "s", "p", int(time.time()) + 60),
            target_path="/ws",
            request_headers=(),
            writer=cap_writer,
            budget=budget,
        )
        await sess.accept()
        sess.enqueue_frame({
            "type": "ws_data",
            "id": "c" * 48,
            "seq": 1,
            "opcode": "binary",
            "data": base64.b64encode(b"x" * 16384).decode("ascii"),
            "fin": False,
        })
        with pytest.raises(TransportError, match="ws-partial-timeout"):
            await sess.receive()
        assert budget.used == 0
        await asyncio.sleep(0.02)
        assert any(f.get("type") == "ws_close" and f.get("code") == 1011 for f in sent_frames)
        await cap_writer.close()

        # 4. Concurrent add_slot_to_policy calls serialize and preserve both slots cleanly.
        from concurrent.futures import ThreadPoolExecutor

        from fleet_manager.gateway_bootstrap import GatewaySlotTemplate

        bundle_dir = tmp_path / "concurrent-policy"
        now = 1_766_100_000
        init_gateway_bundle(
            output_dir=bundle_dir, fleet="demo", gateway="gw", now_epoch=now,
        )
        p_path = bundle_dir / "config" / "policy.json"
        k_dir = bundle_dir / "keys"
        slot_a = GatewaySlotTemplate(
            "slot-alpha", "slot-alpha", "fleet-alpha", "/api/v1/alpha",
            ("GET", "POST"), ("http", "websocket"),
        )
        slot_b = GatewaySlotTemplate(
            "slot-beta", "slot-beta", "fleet-beta", "/api/v1/beta",
            ("GET", "POST"), ("http", "websocket"),
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                add_slot_to_policy,
                policy_path=p_path, keys_dir=k_dir, slot=slot_a,
                callers=[("alpha-caller", ("GET",))], now_epoch=now + 10,
            )
            f2 = pool.submit(
                add_slot_to_policy,
                policy_path=p_path, keys_dir=k_dir, slot=slot_b,
                callers=[("beta-caller", ("GET",))], now_epoch=now + 10,
            )
            r1, r2 = f1.result(), f2.result()
        assert sorted((r1["revision"], r2["revision"])) == [2, 3]
        final_ctx, _ = parse_context(p_path.read_bytes(), lambda: now + 20)
        slot_names = {s.name for s in final_ctx.manifest.slots}
        assert {"slot-alpha", "slot-beta"} <= slot_names

    asyncio.run(scenario())


def test_reassembly_budget_caps_shared_memory_and_releases_on_clear() -> None:
    import base64

    budget = ReassemblyBudget(limit=32768)
    buf_a = ReassemblyBuffer(budget)
    buf_b = ReassemblyBuffer(budget)
    chunk_16k = base64.b64encode(b"a" * 16384).decode("ascii")
    assert buf_a.feed(
        {"type": "ws_data", "id": "x" * 48, "seq": 1, "opcode": "binary", "data": chunk_16k, "fin": False}
    ) is None
    assert buf_b.feed(
        {"type": "ws_data", "id": "y" * 48, "seq": 1, "opcode": "binary", "data": chunk_16k, "fin": False}
    ) is None
    assert budget.used == 32768
    with pytest.raises(TransportError, match="ws-reassembly-limit"):
        buf_a.feed(
            {"type": "ws_data", "id": "x" * 48, "seq": 2, "opcode": "binary", "data": chunk_16k, "fin": True}
        )
    buf_b.clear()
    assert budget.used == 16384
    result = buf_a.feed(
        {"type": "ws_data", "id": "x" * 48, "seq": 2, "opcode": "binary", "data": chunk_16k, "fin": True}
    )
    assert result is not None and len(result[1]) == 32768
    assert budget.used == 0


def test_additive_policy_preserves_incumbent_fingerprints_and_refuses_widening(tmp_path: Path) -> None:
    now = 1_766_100_000
    bundle_dir = tmp_path / "gw"
    init_gateway_bundle(
        output_dir=bundle_dir,
        fleet="demo-fleet",
        gateway="ctrl-gw",
        now_epoch=now,
    )
    policy_path = bundle_dir / "config" / "policy.json"
    keys_dir = bundle_dir / "keys"
    before_ctx, _ = parse_context(policy_path.read_bytes(), lambda: now + 10)
    before_slot_fps = dict(before_ctx.slot_fingerprints)
    before_caller_fps = dict(before_ctx.caller_fingerprints)
    before_ca = (bundle_dir / "tls" / "gateway-ca.pem").read_bytes()

    # Refuses widening existing fleet-client principal.
    with pytest.raises(PlanError, match="already exists"):
        add_slot_to_policy(
            policy_path=policy_path,
            keys_dir=keys_dir,
            slot=BRIDGE_SLOT_TEMPLATE,
            callers=[("fleet-client", ("GET", "POST"))],
            now_epoch=now + 20,
        )

    # Additive update adds bridge + dedicated principals with zero incumbent fingerprint drift.
    summary = add_slot_to_policy(
        policy_path=policy_path,
        keys_dir=keys_dir,
        slot=BRIDGE_SLOT_TEMPLATE,
        callers=[
            ("bridge-caller", ("GET", "POST")),
            ("spoke-example1", ("GET", "POST")),
        ],
        now_epoch=now + 20,
    )
    assert summary["revision"] == 2
    assert summary["previous_revision"] == 1
    assert (bundle_dir / "tls" / "gateway-ca.pem").read_bytes() == before_ca

    after_ctx, _ = parse_context(policy_path.read_bytes(), lambda: now + 30)
    after_slot_fps = dict(after_ctx.slot_fingerprints)
    after_caller_fps = dict(after_ctx.caller_fingerprints)
    for slot_name, fp in before_slot_fps.items():
        assert after_slot_fps[slot_name] == fp
    for caller_name, fp in before_caller_fps.items():
        assert after_caller_fps[caller_name] == fp
    assert "bridge" in after_slot_fps
    assert "bridge-caller" in after_caller_fps
    assert "spoke-example1" in after_caller_fps
    assert (keys_dir / "fleet-bridge.pem").is_file()
    assert (keys_dir / "bridge-caller.pem").is_file()
    assert (keys_dir / "spoke-example1.pem").is_file()


def test_import_orders_buffered_prestart_close_single_chunk_abort_and_fairness() -> None:
    import subprocess
    import sys

    # 1. Both import orders (gateway_policy_update first, gateway_bootstrap first) succeed cleanly.
    for stmt in (
        "import fleet_manager.gateway_policy_update, fleet_manager.gateway_bootstrap",
        "import fleet_manager.gateway_bootstrap, fleet_manager.gateway_policy_update",
    ):
        proc = subprocess.run([sys.executable, "-c", stmt], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    async def scenario() -> None:
        # 2. Buffered ws_open + ws_close(1001) before task starts retires active_ws cleanly.
        from fleet_manager.gateway_service_handler import CallerContext

        async def _dummy_http(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200)

        async def _dummy_ws(sess: WebSocketSession) -> None:
            await sess.accept()

        conn = ServiceConnector(
            slot="bridge",
            gateway_origin="https://127.0.0.1:8443",
            proof_key=object(),
            handler=HandlerBinding("f", "g", _dummy_http, websocket_handle=_dummy_ws),
            machine_principal="fleet-bridge",
            machine_audience="https://127.0.0.1:8443",
        )

        class _NoopSocket:
            async def send_str(self, raw: str) -> None:
                return

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                return True

        conn._channel_writer = ws_mod.ChannelWriter(_NoopSocket())
        conn._ws_budget = ReassemblyBudget()
        cid = "d" * 48
        conn._dispatch_ws_frame(
            "ws_open",
            cid,
            {
                "type": "ws_open",
                "id": cid,
                "target": "/ws",
                "headers": {},
                "context": {
                    "fleet": "f",
                    "gateway": "g",
                    "slot": "bridge",
                    "principal": "p",
                    "expires_at": int(time.time()) + 60,
                },
            },
        )
        # Immediately deliver abortive ws_close BEFORE yielding to the event loop.
        conn._dispatch_ws_frame(
            "ws_close", cid, {"type": "ws_close", "id": cid, "code": 1001, "reason": "gone"},
        )
        await asyncio.sleep(0.02)
        assert cid not in conn.active_ws
        assert cid in conn.retired_ws
        await conn._channel_writer.close()

        # 3. Single-chunk and empty-message queued send timeout invokes on_partial_abort.
        block_send = asyncio.Event()

        class _BlockedSocket:
            async def send_str(self, raw: str) -> None:
                await block_send.wait()

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                return True

        for payload in (b"", b"small-single-chunk"):
            aborted = False

            def _mark_aborted() -> None:
                nonlocal aborted
                aborted = True

            bw = ws_mod.ChannelWriter(_BlockedSocket())
            # Occupy pump with one high-priority frame so the queued low frame times out.
            h_task = asyncio.create_task(bw.send({"type": "h"}, high_priority=True))
            await asyncio.sleep(0.01)
            flow = ws_mod.WindowFlow()
            with pytest.raises(TransportError, match="ws-stalled"):
                await ws_mod.send_chunked_ws_message(
                    bw,
                    "e" * 48,
                    flow,
                    "text",
                    payload,
                    on_partial_abort=_mark_aborted,
                    stall_timeout=0.05,
                )
            assert aborted
            block_send.set()
            await h_task
            await bw.close()
            block_send.clear()

        # 4. Weighted fairness: sustained high-priority frames still drain low-priority ws_data.
        emitted: list[str] = []

        class _RecordSocket:
            async def send_str(self, raw: str) -> None:
                emitted.append(json.loads(raw)["type"])
                await asyncio.sleep(0)

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                return True

        rw = ws_mod.ChannelWriter(_RecordSocket())
        tasks = [
            asyncio.create_task(rw.send({"type": f"h{i}"}, high_priority=True))
            for i in range(12)
        ]
        low_task = asyncio.create_task(rw.send({"type": "ws_data"}, high_priority=False))
        await asyncio.gather(*tasks, low_task)
        assert "ws_data" in emitted
        # Low-priority frame ran before all 12 high frames finished (HIGH_BURST_BEFORE_LOW == 8).
        assert emitted.index("ws_data") <= 9
        await rw.close()
        del CallerContext

    asyncio.run(scenario())


def test_cancelled_close_releases_grant_and_writer_failure_recovers_connector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async def http_handler(req: ServiceRequest) -> ServiceResponse:
            return ServiceResponse(200, (("content-type", "application/json"),), b'{"ok":true}')

        async def ws_handler(session: WebSocketSession) -> None:
            await session.accept()
            msg = await session.receive()
            if msg is not None:
                await session.send_text("reconnected:" + msg[1].decode("utf-8"))

        binding = HandlerBinding("test-fleet", "test-gw", http_handler, websocket_handle=ws_handler)
        async with _MachineGatewayRig(tmp_path) as rig:
            connector = await rig.attach("bridge", "fleet-bridge", binding)
            tls = verified_tls(str(rig.ca_path))

            # 1. Transient ChannelWriter send failure closes service socket and connector reconnects.
            assert connector._channel_writer is not None
            first_channel = rig.state.channels["bridge"]
            orig_send = connector._channel_writer._ws.send_str
            failed_once = False

            async def fail_once(raw: str) -> None:
                nonlocal failed_once
                if not failed_once:
                    failed_once = True
                    raise OSError("transient write failure")
                await orig_send(raw)

            monkeypatch.setattr(connector._channel_writer._ws, "send_str", fail_once)
            connector._channel_writer.send_nowait({"type": "ws_ack", "id": "0" * 48, "seq": 1})
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                cur = rig.state.channels.get("bridge")
                if cur is not None and cur is not first_channel and connector.connected.is_set():
                    break
                await asyncio.sleep(0.05)
            assert rig.state.channels.get("bridge") is not first_channel
            assert connector.connected.is_set()

            async with aiohttp.ClientSession(trust_env=False) as client:
                hdr = await rig.auth_headers(
                    client,
                    principal="spoke-a",
                    slot="bridge",
                    method="GET",
                    path_and_query="/api/v1/bridge/after-recover",
                )
                async with client.ws_connect(
                    rig.origin + "/api/v1/bridge/after-recover",
                    headers=hdr,
                    ssl=tls,
                    compress=0,
                ) as ws:
                    await ws.send_str("ok")
                    assert await asyncio.wait_for(ws.receive_str(), 3.0) == "reconnected:ok"

            # 2. Cancellation during close_socket still releases CallerGrant and active_ws.
            orig_close = getattr(ws_mod, "close_socket")

            async def cancel_on_close(*args: Any, **kwargs: Any) -> None:
                raise asyncio.CancelledError

            monkeypatch.setattr(ws_mod, "close_socket", cancel_on_close)
            try:
                async with aiohttp.ClientSession(trust_env=False) as client:
                    hdr2 = await rig.auth_headers(
                        client,
                        principal="spoke-b",
                        slot="bridge",
                        method="GET",
                        path_and_query="/api/v1/bridge/cancel-close",
                    )
                    async with client.ws_connect(
                        rig.origin + "/api/v1/bridge/cancel-close",
                        headers=hdr2,
                        ssl=tls,
                        compress=0,
                    ) as ws2:
                        await ws2.close()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and rig.state.active_ws != 0:
                    await asyncio.sleep(0.02)
                assert rig.state.active_ws == 0
                assert not rig.state.authority._callers
            finally:
                monkeypatch.setattr(ws_mod, "close_socket", orig_close)

    asyncio.run(scenario())


def test_expired_context_skips_handler_and_ack_inbox_faults_notify_gateway() -> None:
    async def scenario() -> None:
        from fleet_manager.gateway_service_handler import CallerContext

        sent: list[dict[str, Any]] = []

        class _RecSocket:
            async def send_str(self, raw: str) -> None:
                sent.append(json.loads(raw))

            async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
                return True

        writer = ws_mod.ChannelWriter(_RecSocket())
        budget = ReassemblyBudget()

        # 1. Expired caller context never invokes handler and sends ws_reject(401, caller-context-expired).
        invoked = False

        async def _should_not_run(session: WebSocketSession) -> None:
            nonlocal invoked
            invoked = True
            await session.accept()

        expired_sess = WebSocketSession(
            tunnel_id="1" * 48,
            context=CallerContext("f", "g", "s", "p", int(time.time()) - 10),
            target_path="/ws",
            request_headers=(),
            writer=writer,
            budget=budget,
        )
        await ws_mod.run_ws_handler(expired_sess, _should_not_run)
        assert not invoked
        assert any(
            f.get("type") == "ws_reject"
            and f.get("status") == 401
            and f.get("code") == "caller-context-expired"
            for f in sent
        )

        # 2. Invalid ACK and inbox overflow notify Gateway with ws_close and return False.
        sent.clear()
        live_sess = WebSocketSession(
            tunnel_id="2" * 48,
            context=CallerContext("f", "g", "s", "p", int(time.time()) + 60),
            target_path="/ws",
            request_headers=(),
            writer=writer,
            budget=budget,
        )
        await live_sess.accept()
        assert live_sess.on_ack(999) is False
        await asyncio.sleep(0.02)
        assert any(
            f.get("type") == "ws_close" and f.get("id") == "2" * 48 and f.get("code") == 1002
            for f in sent
        )

        sent.clear()
        ov_sess = WebSocketSession(
            tunnel_id="3" * 48,
            context=CallerContext("f", "g", "s", "p", int(time.time()) + 60),
            target_path="/ws",
            request_headers=(),
            writer=writer,
            budget=budget,
        )
        await ov_sess.accept()
        while not ov_sess._inbox.full():
            assert ov_sess.enqueue_frame({"type": "ws_data"}) is True
        assert ov_sess.enqueue_frame({"type": "ws_data"}) is False
        await asyncio.sleep(0.02)
        assert any(
            f.get("type") == "ws_close" and f.get("id") == "3" * 48 and f.get("code") == 1008
            for f in sent
        )
        await writer.close()

    asyncio.run(scenario())
