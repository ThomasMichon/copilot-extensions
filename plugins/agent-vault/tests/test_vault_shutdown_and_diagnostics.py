"""Regression tests for bounded client close during shutdown and ensure-selected diagnostics (#2408)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any, cast

import pytest

from agent_vault import service, service_connections, service_generation
from agent_vault.rendezvous import Endpoint


class _AbortTrackingTransport:
    def __init__(self) -> None:
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


class _StalledWriter:
    def __init__(self, *, stall_drain: bool, stall_wait_closed: bool) -> None:
        self.stall_drain = stall_drain
        self.stall_wait_closed = stall_wait_closed
        self.transport = _AbortTrackingTransport()
        self.closed = False
        self.written: list[bytes] = []

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return ("127.0.0.1", 55555) if name == "peername" else default

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        if self.stall_drain:
            await asyncio.Event().wait()

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        if self.stall_wait_closed:
            await asyncio.Event().wait()


class _OneLineReader:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def readline(self) -> bytes:
        return self._payload


class _MinimalVault:
    _shutdown = False
    _runtime_can_work = True

    def _handle_admitted_request(
        self, request: dict[str, Any], peer: str, transport: str,
    ) -> dict[str, Any]:
        if request.get("action") == "stop":
            self._shutdown = True
            return {"ok": True}
        return {"ok": True, "action": request.get("action")}

    def handle_request(
        self, request: dict[str, Any], peer: str, transport: str,
    ) -> dict[str, Any]:
        return self._handle_admitted_request(request, peer, transport)


@pytest.mark.parametrize(
    ("stall_drain", "stall_wait_closed"),
    [(True, False), (False, True), (True, True)],
)
def test_stalled_client_transport_does_not_wedge_vault_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    stall_drain: bool,
    stall_wait_closed: bool,
) -> None:
    monkeypatch.setattr(service_connections, "CLIENT_DRAIN_TIMEOUT", 0.05)
    monkeypatch.setattr(service_connections, "CLIENT_CLOSE_TIMEOUT", 0.05)

    vault = _MinimalVault()
    connections = service_connections.VaultConnections(
        cast(Any, vault), service.handle_client,
    )
    reader = _OneLineReader(b'{"action":"stop"}\n')
    writer = _StalledWriter(
        stall_drain=stall_drain, stall_wait_closed=stall_wait_closed,
    )
    cleaned: list[bool] = []

    async def exercise() -> None:
        connections.accept(
            cast(asyncio.StreamReader, reader),
            cast(asyncio.StreamWriter, writer),
            transport="tcp",
        )
        await asyncio.sleep(0.01)
        await asyncio.wait_for(
            connections.close([], [], lambda: cleaned.append(True)),
            timeout=3.0,
        )

    asyncio.run(exercise())
    assert writer.closed is True
    assert writer.transport.aborted is True
    assert cleaned == [True]


@pytest.mark.parametrize(
    ("selected_ok", "endpoint", "health", "expected_fragment"),
    [
        (False, None, None, "selection-superseded"),
        (True, None, None, "no-endpoint"),
        (
            True,
            Endpoint("tcp", "127.0.0.1:43210", pid=1111),
            None,
            "endpoint-unreachable (pid=1111, transport=tcp)",
        ),
        (
            True,
            Endpoint("tcp", "127.0.0.1:43210", pid=2222),
            {
                "ok": True,
                "pid": 2222,
                "generation_protocol": service_generation.PROTOCOL,
                "runtime_generation": "0.0.0-old",
                "accepting_work": True,
            },
            "generation-mismatch (pid=2222, observed='0.0.0-old'",
        ),
        (
            True,
            Endpoint("tcp", "127.0.0.1:43210", pid=3333),
            {
                "ok": True,
                "pid": 3333,
                "generation_protocol": service_generation.PROTOCOL,
                "runtime_generation": service_generation.PROCESS_GENERATION,
                "accepting_work": False,
                "predecessor_retirement": "grace",
                "auth_handoff": "not-requested",
            },
            "not-accepting-work (pid=3333, accepting_work=False, predecessor_retirement='grace'",
        ),
    ],
)
def test_ensure_selected_emits_diagnostic_reason_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selected_ok: bool,
    endpoint: Endpoint | None,
    health: dict[str, Any] | None,
    expected_fragment: str,
) -> None:
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(service_generation, "selected", lambda: selected_ok)
    monkeypatch.setattr(service_generation, "selected_generation", lambda: "9.9.9-other")
    monkeypatch.setattr(service_generation, "read_endpoint", lambda _root: endpoint)
    monkeypatch.setattr(service_generation, "endpoint_health", lambda _ep: health)
    monkeypatch.setattr("agent_vault.launch.request_interactive_owner", lambda: False)
    monkeypatch.setattr("agent_vault.launch.spawn_service", lambda _args: None)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    assert service_generation.ensure_selected(timeout=0.01) is False
    stderr = capsys.readouterr().err
    assert "agent-vault ensure-selected not ready" in stderr
    assert expected_fragment in stderr
