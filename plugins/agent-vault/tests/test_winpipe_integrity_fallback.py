"""Regression tests for Windows named-pipe integrity labeling and alt TCP fallback."""

from __future__ import annotations

import asyncio
import ctypes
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
    applied: list[str] = []

    class FakeLoop:
        async def start_serving_pipe(self, _factory: Any, _path: str) -> list[Any]:
            return [SimpleNamespace(close=lambda: None)]

    monkeypatch.setattr(winpipe, "IS_WINDOWS", True)
    monkeypatch.setattr(asyncio, "get_event_loop", lambda: FakeLoop())

    def fake_label(pipe_path: str) -> bool:
        applied.append(pipe_path)
        raise OSError("simulated label failure")

    monkeypatch.setattr(winpipe, "_apply_medium_integrity_label", fake_label)
    servers = asyncio.run(
        winpipe.start_pipe_server(r"\\.\pipe\agent-vault-test", lambda r, w: None),
    )
    assert len(servers) == 1
    assert applied == [r"\\.\pipe\agent-vault-test"]


@pytest.mark.parametrize(
    ("create_handle", "convert_ok", "sacl_ok", "sacl_present", "set_rc", "expected"),
    [
        (788, 1, 1, 1, 0, True),
        (winpipe._INVALID_HANDLE_VALUE, 1, 1, 1, 0, False),
        (788, 0, 1, 1, 0, False),
        (788, 1, 0, 1, 0, False),
        (788, 1, 1, 0, 0, False),
        (788, 1, 1, 1, 5, False),
    ],
)
def test_apply_medium_integrity_label_helper_paths(
    monkeypatch: pytest.MonkeyPatch,
    create_handle: Any,
    convert_ok: int,
    sacl_ok: int,
    sacl_present: int,
    set_rc: int,
    expected: bool,
) -> None:
    calls: dict[str, Any] = {"freed": 0, "closed": 0}

    class FakeFn:
        def __init__(self, impl: Any) -> None:
            self._impl = impl
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, *args: Any) -> Any:
            return self._impl(*args)

    def _create_file(path: str, access: int, *_rest: Any) -> Any:
        calls["create"] = (path, access)
        return create_handle

    def _convert(sddl: str, rev: int, sd_ptr: Any, _size: Any) -> int:
        calls["sddl"] = (sddl, rev)
        if convert_ok:
            sd_ptr._obj.value = 0x1234
        return convert_ok

    def _get_sacl(_sd: Any, present_ptr: Any, sacl_ptr: Any, _def_ptr: Any) -> int:
        if sacl_ok:
            present_ptr._obj.value = sacl_present
            sacl_ptr._obj.value = 0x5678
        return sacl_ok

    def _set_info(
        handle: Any, obj_type: int, sec_info: int,
        owner: Any, group: Any, dacl: Any, sacl: Any,
    ) -> int:
        calls["set_info"] = (handle.value, obj_type, sec_info, owner, group, dacl, sacl.value)
        return set_rc

    def _local_free(_sd: Any) -> None:
        calls["freed"] += 1

    def _close_handle(_h: Any) -> int:
        calls["closed"] += 1
        return 1

    fake_k32 = SimpleNamespace(
        CreateFileW=FakeFn(_create_file),
        CloseHandle=FakeFn(_close_handle),
        LocalFree=FakeFn(_local_free),
    )
    fake_advapi32 = SimpleNamespace(
        ConvertStringSecurityDescriptorToSecurityDescriptorW=FakeFn(_convert),
        GetSecurityDescriptorSacl=FakeFn(_get_sacl),
        SetSecurityInfo=FakeFn(_set_info),
    )
    fake_windll = SimpleNamespace(advapi32=fake_advapi32, kernel32=fake_k32)

    monkeypatch.setattr(winpipe, "IS_WINDOWS", True)
    monkeypatch.setattr(winpipe, "_kernel32", lambda: fake_k32)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

    assert winpipe._apply_medium_integrity_label(r"\\.\pipe\agent-vault-test") is expected
    assert calls["create"] == (r"\\.\pipe\agent-vault-test", winpipe._WRITE_OWNER)
    if create_handle != winpipe._INVALID_HANDLE_VALUE:
        assert calls["closed"] == 1
        assert calls["freed"] == (1 if convert_ok else 0)
    else:
        assert calls["closed"] == 0
        assert calls["freed"] == 0
    if expected:
        assert calls["sddl"] == ("S:(ML;;NW;;;ME)", 1)
        assert calls["set_info"] == (
            788,
            winpipe._SE_KERNEL_OBJECT,
            winpipe._LABEL_SECURITY_INFORMATION,
            None,
            None,
            None,
            0x5678,
        )
