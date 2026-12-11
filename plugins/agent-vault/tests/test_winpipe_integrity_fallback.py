"""Regression tests for Windows named-pipe integrity labeling and alt TCP fallback."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agent_vault import command_transport, winpipe
from agent_vault.config import ResolvedVault
from agent_vault.extensions import ExtensionRegistry, TransportContext
from agent_vault.rendezvous import Endpoint, EndpointStateError, EndpointUnavailable


def _windows_boundary(
    discovered: Endpoint | None,
    *,
    pipe_send: Any,
    tcp_send: Any,
) -> command_transport.TransportBoundary:
    context = ResolvedVault(
        vault_name=None,
        kpdb=r"C:\vault\test.kdbx",
        group="Test",
        port=19999,
        sources={"vault": "default", "kpdb": "global", "group": "global", "port": "default"},
    )
    return command_transport.TransportBoundary(
        resolve_context=lambda: context,
        discover=lambda _ctx, strict=False: discovered,
        socket_send=lambda *a, **kw: None,
        tcp_send=tcp_send,
        pipe_send=pipe_send,
        registry=ExtensionRegistry,
        transport_context=TransportContext,
        is_windows=True,
        is_wsl=False,
        host="127.0.0.1",
        unavailable=EndpointUnavailable,
        invalid=EndpointStateError,
    )


@pytest.mark.parametrize("strict_endpoint", [True, False])
def test_windows_pipe_failure_falls_back_to_advertised_alt_tcp(strict_endpoint: bool) -> None:
    pipe_calls: list[str] = []
    tcp_calls: list[tuple[str, int]] = []
    discovered = Endpoint(
        transport="pipe",
        address=r"\\.\pipe\agent-vault.41040",
        pid=41040,
        alt=(Endpoint(transport="tcp", address="127.0.0.1:59948", pid=41040),),
    )

    def fake_pipe(path: str, _req: dict[str, Any], _timeout: float | None) -> None:
        pipe_calls.append(path)
        return None

    def fake_tcp(
        _req: dict[str, Any], host: str, port: int, _timeout: float | None,
    ) -> dict[str, Any]:
        tcp_calls.append((host, port))
        return {"ok": True, "pid": 41040}

    boundary = _windows_boundary(discovered, pipe_send=fake_pipe, tcp_send=fake_tcp)
    reply = command_transport.send_command(
        boundary,
        {"action": "ping"},
        strict_endpoint=strict_endpoint,
        require_endpoint=strict_endpoint,
    )
    assert pipe_calls == [r"\\.\pipe\agent-vault.41040"]
    assert tcp_calls == [("127.0.0.1", 59948)]
    assert reply is not None
    assert reply["ok"] is True
    assert reply["_transport"] == "discovered-tcp"


def test_windows_strict_endpoint_without_alt_tcp_does_not_dial_legacy_port() -> None:
    tcp_calls: list[tuple[str, int]] = []
    discovered = Endpoint(
        transport="pipe",
        address=r"\\.\pipe\agent-vault.41040",
        pid=41040,
        alt=(),
    )

    def fake_tcp(
        _req: dict[str, Any], host: str, port: int, _timeout: float | None,
    ) -> dict[str, Any]:
        tcp_calls.append((host, port))
        return {"ok": True}

    boundary = _windows_boundary(
        discovered,
        pipe_send=lambda *_a: None,
        tcp_send=fake_tcp,
    )
    reply = command_transport.send_command(
        boundary,
        {"action": "ping"},
        strict_endpoint=True,
        require_endpoint=True,
    )
    assert reply is None
    assert tcp_calls == []


def test_start_pipe_server_applies_medium_integrity_label_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[int] = []

    class FakeLoop:
        async def start_serving_pipe(self, _factory: Any, _path: str) -> list[Any]:
            return [
                SimpleNamespace(_pipe=SimpleNamespace(handle=400)),
                SimpleNamespace(_pipe=SimpleNamespace(handle=404)),
            ]

    monkeypatch.setattr(winpipe, "IS_WINDOWS", True)
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: FakeLoop())

    def fake_label(handle: int) -> bool:
        applied.append(handle)
        if handle == 404:
            raise OSError("simulated label failure")
        return True

    monkeypatch.setattr(winpipe, "_apply_medium_integrity_label", fake_label)
    servers = asyncio.run(
        winpipe.start_pipe_server(r"\\.\pipe\agent-vault-test", lambda r, w: None),
    )
    assert len(servers) == 2
    assert applied == [400, 404]
