from __future__ import annotations

import ctypes
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_dispatch import netinfo, windows_wsl_adapter as native


def _unicast(ip: str, *, state: int = 4) -> tuple[native._Unicast, native._SockaddrIn]:
    sockaddr = native._SockaddrIn(Family=socket.AF_INET)
    sockaddr.IPv4[:] = socket.inet_aton(ip)
    unicast = native._Unicast(
        Address=native._SocketAddress(ctypes.addressof(sockaddr), ctypes.sizeof(sockaddr)),
        DadState=state,
    )
    return unicast, sockaddr


def test_native_adapter_list_ignores_lan_and_nonpreferred_wsl_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan, lan_addr = _unicast("192.0.2.4")
    tentative, tentative_addr = _unicast("192.0.2.9", state=1)
    preferred, preferred_addr = _unicast("192.0.2.17")
    keep_alive = (lan_addr, tentative_addr, preferred_addr)
    tentative.Next = ctypes.pointer(preferred)
    wsl = native._Adapter(
        FriendlyName="vEthernet (WSL (Hyper-V firewall))", FirstUnicastAddress=ctypes.pointer(tentative),
    )
    sizes: list[int] = []

    def get_addresses(
        _family: int, _flags: int, _reserved: None, adapters: ctypes._Pointer[native._Adapter],
        size: ctypes._Pointer[ctypes.c_uint32],
    ) -> int:
        sizes.append(size.contents.value)
        if len(sizes) == 1:
            size.contents.value = 24 * 1024
            return 111
        adapters[0] = native._Adapter(
            Next=ctypes.pointer(wsl), FriendlyName="Ethernet", FirstUnicastAddress=ctypes.pointer(lan),
        )
        return 0

    monkeypatch.setattr(native, "_native_get_addresses", lambda: get_addresses)
    assert native._read_adapters() == (True, "192.0.2.17")
    assert sizes == [15 * 1024, 24 * 1024]
    del keep_alive


def test_bind_fails_closed_when_matching_adapter_has_no_usable_ipv4(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wildcard, address = _unicast("0.0.0.0")  # noqa: S104 -- invalid observed address, never bound
    adapter = native._Adapter(FriendlyName="vEthernet (WSL)", FirstUnicastAddress=ctypes.pointer(wildcard))
    result = native._find_wsl_ipv4(ctypes.pointer(adapter))
    assert result == (True, None)
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(netinfo, "query_wsl_adapter", lambda _timeout: result)
    with pytest.raises(RuntimeError, match="vEthernet query status: no-ipv4"):
        netinfo.resolve_bind_host(tmp_path / ".wslconfig", probe_timeout=2.0)
    del address


def test_native_failure_is_not_treated_as_an_absent_adapter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "_native_get_addresses", lambda: lambda *_args: 5)
    with pytest.raises(native.WslAdapterError, match=r"GetAdaptersAddresses failed \(Win32 error 5\)"):
        netinfo.resolve_bind_host(tmp_path / ".wslconfig", probe_timeout=2.0)


def test_native_timeout_does_not_launch_duplicate_observations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "_pending", None)
    entered = threading.Event()
    release = threading.Event()
    attempts: list[None] = []

    def stalled() -> tuple[bool, str]:
        attempts.append(None)
        entered.set()
        release.wait(5)
        return True, "192.0.2.17"

    monkeypatch.setattr(native, "_read_adapters", stalled)
    try:
        with pytest.raises(native.WslAdapterError, match="GetAdaptersAddresses timed out"):
            native.query_wsl_adapter(0.02)
        assert entered.wait(1)
        with pytest.raises(native.WslAdapterError, match="GetAdaptersAddresses timed out"):
            native.query_wsl_adapter(0.02)
        assert len(attempts) == 1
    finally:
        release.set()
        pending = native._pending
        if pending is not None:
            assert pending.done.wait(1)
    assert native.query_wsl_adapter(1) == (True, "192.0.2.17")
