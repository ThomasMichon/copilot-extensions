from __future__ import annotations

import ctypes
import socket
import sys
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


@pytest.mark.parametrize("alias", ["vEthernet (WSL (Hyper-V firewall))", "vEthernet (WSL) 2"])
def test_native_adapter_list_ignores_lan_and_nonpreferred_wsl_addresses(
    monkeypatch: pytest.MonkeyPatch, alias: str,
) -> None:
    lan, lan_addr = _unicast("192.0.2.4")
    tentative, tentative_addr = _unicast("192.0.2.9", state=1)
    preferred, preferred_addr = _unicast("192.0.2.17")
    keep_alive = (lan_addr, tentative_addr, preferred_addr)
    tentative.Next = ctypes.pointer(preferred)
    wsl = native._Adapter(
        FriendlyName=alias, Description="Hyper-V Virtual Ethernet Adapter #2",
        FirstUnicastAddress=ctypes.pointer(tentative),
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


@pytest.mark.parametrize("winerror", [5, 232])
def test_native_failure_is_not_treated_as_an_absent_adapter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, winerror: int,
) -> None:
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "_native_get_addresses", lambda: lambda *_args: winerror)
    with pytest.raises(native.WslAdapterError, match=rf"GetAdaptersAddresses failed \(Win32 error {winerror}\)"):
        netinfo.resolve_bind_host(tmp_path / ".wslconfig", probe_timeout=2.0)


def test_unrecognized_wsl_alias_is_not_treated_as_absent() -> None:
    adapter = native._Adapter(FriendlyName="vEthernet (WSL) 2", Description="Ethernet device")
    with pytest.raises(native.WslAdapterError, match="unrecognized WSL virtual Ethernet adapter alias"):
        native._find_wsl_ipv4(ctypes.pointer(adapter))


def test_lan_only_scan_does_not_supply_a_nat_bind(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lan, sockaddr = _unicast("192.0.2.4")
    adapter = native._Adapter(FriendlyName="Ethernet", FirstUnicastAddress=ctypes.pointer(lan))
    result = native._find_wsl_ipv4(ctypes.pointer(adapter))
    assert result == (False, None)
    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(netinfo, "query_wsl_adapter", lambda _timeout: result)
    profile = tmp_path / ".wslconfig"
    assert netinfo.resolve_bind_host(profile, probe_timeout=2.0) == "127.0.0.1"
    profile.write_text("[wsl2]\nnetworkingMode=nat\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="vEthernet query status: absent"):
        netinfo.resolve_bind_host(profile, probe_timeout=2.0)
    del sockaddr


def test_startup_passes_the_first_native_failure_to_its_retry_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    calls: list[float] = []

    def observe(timeout: float) -> tuple[bool, str | None]:
        calls.append(timeout)
        raise native.WslAdapterError("first native observation timed out")

    monkeypatch.setattr(netinfo, "query_wsl_adapter", observe)
    with pytest.raises(native.WslAdapterError, match="first native observation timed out"):
        netinfo.resolve_coordinator_bind_host("127.0.0.1", None, env={"AGENT_DISPATCH_BIND_RETRIES": "1"})
    assert calls == [20.0]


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
    assert len(attempts) == 2
