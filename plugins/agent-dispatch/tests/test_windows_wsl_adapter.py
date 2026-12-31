from __future__ import annotations

import ctypes
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from agent_dispatch import netinfo, windows_wsl_adapter as native

_WSL_SWITCH = "790e58b4-7939-4434-9358-89ae7ddbe87e"
_LAN_SWITCH = "42de393e-a76d-4c98-9f19-bec2e780d1ce"
_PORT = "1a0bd47f-f722-47b6-aa5c-d4b48de0277f"
_INTERFACE = "078a8be9-9b99-43d2-8e90-260f8a6e5835"
_ADAPTER_NAME = f"{{{_INTERFACE}}}".encode("ascii")


class _RegistryKey(str):
    def __enter__(self) -> _RegistryKey:
        return self

    def __exit__(self, *_args: object) -> None:
        pass


def _mock_switch_registry(
    monkeypatch: pytest.MonkeyPatch, *, switch: str, owner: str, denied: bool = False,
) -> None:
    root = r"hklm\SYSTEM\CurrentControlSet\Services\vmsmp\Parameters"
    switch_path = rf"{root}\SwitchList\{switch}"
    nic_path = rf"{root}\NicList\{_PORT}"
    values = {"SwitchName": owner.upper(), "DeviceGuid": "\\Device\\{" + _INTERFACE.upper() + "}"}

    def open_key(parent: str, subkey: str) -> _RegistryKey:
        path = rf"{parent}\{subkey}"
        if path == nic_path and denied:
            raise PermissionError("test registry access denied")
        if path not in (root, switch_path, nic_path):
            raise FileNotFoundError(path)
        return _RegistryKey(path)

    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setitem(
        sys.modules, "winreg", SimpleNamespace(
            HKEY_LOCAL_MACHINE="hklm", REG_SZ=1, OpenKey=open_key,
            QueryInfoKey=lambda key: (int(key == switch_path), 0, 0),
            EnumKey=lambda *_args: _PORT,
            QueryValueEx=lambda _key, name: (values[name], 1),
        ),
    )


def _unicast(ip: str, *, state: int = 4) -> tuple[native._Unicast, native._SockaddrIn]:
    sockaddr = native._SockaddrIn(Family=socket.AF_INET)
    sockaddr.IPv4[:] = socket.inet_aton(ip)
    unicast = native._Unicast(
        Address=native._SocketAddress(ctypes.addressof(sockaddr), ctypes.sizeof(sockaddr)),
        DadState=state,
    )
    return unicast, sockaddr


@pytest.mark.parametrize(("alias", "switch"), [
    ("vEthernet (WSL (Hyper-V firewall))", _WSL_SWITCH),
    ("vEthernet (WSL) 2", "b95d0c5e-57d4-412b-b571-18a81a16e005"),
])
def test_native_adapter_list_ignores_lan_and_nonpreferred_wsl_addresses(
    monkeypatch: pytest.MonkeyPatch, alias: str, switch: str,
) -> None:
    _mock_switch_registry(monkeypatch, switch=switch, owner=switch)
    lan, lan_addr = _unicast("192.0.2.4")
    tentative, tentative_addr = _unicast("192.0.2.9", state=1)
    preferred, preferred_addr = _unicast("192.0.2.17")
    keep_alive = (lan_addr, tentative_addr, preferred_addr)
    tentative.Next = ctypes.pointer(preferred)
    wsl = native._Adapter(
        AdapterName=_ADAPTER_NAME, FriendlyName=alias, Description="Hyper-V Virtual Ethernet Adapter #2",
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
    assert native._read_adapters().result == (True, "192.0.2.17")
    assert sizes == [15 * 1024, 24 * 1024]
    del keep_alive


def test_bind_fails_closed_when_matching_adapter_has_no_usable_ipv4(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wildcard, address = _unicast("0.0.0.0")  # noqa: S104 -- invalid observed address, never bound
    adapter = native._Adapter(
        AdapterName=_ADAPTER_NAME, FriendlyName="vEthernet (WSL)", Description="Hyper-V Virtual Ethernet Adapter",
        FirstUnicastAddress=ctypes.pointer(wildcard),
    )
    monkeypatch.setattr(native, "_wsl_nat_interfaces", lambda: {UUID(_INTERFACE)})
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


@pytest.mark.parametrize(("alias", "description"), [
    ("vEthernet (WSL)", "Ethernet device"),
    ("vEthernet (WSL (Hyper-V firewall))", "Ethernet device"),
    ("vEthernet (WSL) 2", "Ethernet device"),
    ("vEthernet (WSL-NAT)", "Hyper-V Virtual Ethernet Adapter"),
])
def test_unrecognized_wsl_alias_is_not_treated_as_absent(alias: str, description: str) -> None:
    lan, sockaddr = _unicast("192.0.2.4")
    adapter = native._Adapter(
        FriendlyName=alias, Description=description, FirstUnicastAddress=ctypes.pointer(lan),
    )
    with pytest.raises(native.WslAdapterError) as error:
        native._find_wsl_ipv4(ctypes.pointer(adapter))
    assert alias in str(error.value)
    assert "AGENT_DISPATCH_HOST" in str(error.value)
    del sockaddr


@pytest.mark.parametrize(("adapter_name", "switch", "owner", "denied", "reason"), [
    (_ADAPTER_NAME, _LAN_SWITCH, _LAN_SWITCH, False, "cannot verify WSL NAT switch ownership"),
    (_ADAPTER_NAME, _WSL_SWITCH, _LAN_SWITCH, False, "cannot verify WSL NAT switch ownership"),
    (b"{1eecf1fa-1b01-4061-be49-338fd0b548fe}", _WSL_SWITCH, _WSL_SWITCH, False, "cannot verify WSL NAT switch ownership"),
    (_ADAPTER_NAME, _WSL_SWITCH, _WSL_SWITCH, True, "test registry access denied"),
])
def test_native_adapter_rejects_unverified_switch_ownership(
    monkeypatch: pytest.MonkeyPatch, adapter_name: bytes, switch: str, owner: str, denied: bool, reason: str,
) -> None:
    _mock_switch_registry(monkeypatch, switch=switch, owner=owner, denied=denied)
    lan, sockaddr = _unicast("192.0.2.4")
    adapter = native._Adapter(
        AdapterName=adapter_name, FriendlyName="vEthernet (WSL (Hyper-V firewall))",
        Description="Hyper-V Virtual Ethernet Adapter", FirstUnicastAddress=ctypes.pointer(lan),
    )
    with pytest.raises(native.WslAdapterError, match=reason) as error:
        native._find_wsl_ipv4(ctypes.pointer(adapter))
    assert "AGENT_DISPATCH_HOST" in str(error.value)
    del sockaddr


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

    def stalled() -> native._AdapterSnapshot:
        attempts.append(None)
        entered.set()
        release.wait(5)
        return native._AdapterSnapshot(time.monotonic(), (True, "192.0.2.17"))

    monkeypatch.setattr(native, "_read_adapters", stalled)
    try:
        with pytest.raises(native.WslAdapterError, match="GetAdaptersAddresses timed out"):
            native.query_wsl_adapter(0.02)
        assert entered.wait(1)
        pending = native._pending
        assert pending is not None
        joined = threading.Event()
        wait = pending.done.wait

        def wait_after_join(timeout: float | None = None) -> bool:
            joined.set()
            return wait(timeout)

        monkeypatch.setattr(pending.done, "wait", wait_after_join)
        with ThreadPoolExecutor(max_workers=1) as pool:
            retry = pool.submit(native.query_wsl_adapter, 1)
            assert joined.wait(1)
            release.set()
            assert retry.result(timeout=1) == (True, "192.0.2.17")
        assert len(attempts) == 1
    finally:
        release.set()
        pending = native._pending
        if pending is not None:
            assert pending.done.wait(1)
    assert native.query_wsl_adapter(1) == (True, "192.0.2.17")
    assert len(attempts) == 2


def test_standalone_probe_waits_for_handoff_without_reusing_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(native, "_pending", None)
    release = threading.Event()
    waiting = threading.Event()
    calls: list[str] = []

    def observe() -> native._AdapterSnapshot:
        if not calls:
            calls.append("192.0.2.17")
            release.wait(5)
        else:
            calls.append("192.0.2.18")
        return native._AdapterSnapshot(time.monotonic(), (True, calls[-1]))

    monkeypatch.setattr(native, "_read_adapters", observe)
    poller = native.WslAdapterPoller(max_age=5)
    try:
        with pytest.raises(native.WslAdapterPending):
            native.query_wsl_adapter(0.02, poller=poller)
        with pytest.raises(native.WslAdapterError, match="timed out waiting for another observation"):
            native.query_wsl_adapter(0.02)
        pending = native._pending
        assert pending is not None
        wait = pending.done.wait

        def wait_for_handoff(timeout: float | None = None) -> bool:
            assert timeout is not None and 0 < timeout <= 2.0
            waiting.set()
            return wait(timeout)

        monkeypatch.setattr(pending.done, "wait", wait_for_handoff)
        with ThreadPoolExecutor(max_workers=1) as pool:
            retry = pool.submit(native.query_wsl_adapter, 2.0)
            assert waiting.wait(1)
            release.set()
            assert retry.result(timeout=2) == (True, "192.0.2.18")
        monkeypatch.setattr(pending.done, "wait", wait)
        assert native.query_wsl_adapter(2.0, poller=poller) == (True, "192.0.2.17")
        assert calls == ["192.0.2.17", "192.0.2.18"]
    finally:
        release.set()


@pytest.mark.parametrize("retarget", [False, True])
def test_late_observation_is_used_only_by_its_original_selection(
    monkeypatch: pytest.MonkeyPatch, retarget: bool,
) -> None:
    monkeypatch.setattr(native, "_pending", None)
    release = threading.Event()
    attempts: list[str] = []

    def observe() -> native._AdapterSnapshot:
        if not attempts:
            attempts.append("192.0.2.17")
            release.wait(5)
            return native._AdapterSnapshot(time.monotonic(), (True, "192.0.2.17"))
        attempts.append("192.0.2.18")
        return native._AdapterSnapshot(time.monotonic(), (True, "192.0.2.18"))

    monkeypatch.setattr(native, "_read_adapters", observe)
    poller = native.WslAdapterPoller(max_age=5)
    poller.select("initial selection")
    try:
        with pytest.raises(native.WslAdapterPending):
            native.query_wsl_adapter(0.02, poller=poller)
    finally:
        release.set()
        pending = native._pending
        assert pending is not None and pending.done.wait(1)

    poller.select("replacement" if retarget else "initial selection")
    expected = "192.0.2.18" if retarget else "192.0.2.17"
    assert native.query_wsl_adapter(1, poller=poller) == (True, expected)
    assert attempts == (["192.0.2.17", "192.0.2.18"] if retarget else ["192.0.2.17"])


@pytest.mark.parametrize("wait_for_worker", [False, True])
def test_handoff_discards_table_that_ages_during_switch_lookup(
    monkeypatch: pytest.MonkeyPatch, wait_for_worker: bool,
) -> None:
    monkeypatch.setattr(native, "_pending", None)
    now = [100.0]
    monkeypatch.setattr(native, "time", SimpleNamespace(monotonic=lambda: now[0]))
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    captures: list[float] = []
    addresses = [_unicast("192.0.2.17"), _unicast("192.0.2.18")]
    create_observation = native._Observation

    def observe_wait(owner: object | None) -> native._Observation:
        observation = create_observation(owner)
        wait = observation.done.wait

        def wait_after_join(timeout: float | None = None) -> bool:
            waiting.set()
            return wait(timeout)

        monkeypatch.setattr(observation.done, "wait", wait_after_join)
        return observation

    def read_table(
        _family: int, _flags: int, _reserved: None, adapters: ctypes._Pointer[native._Adapter],
        _size: ctypes._Pointer[ctypes.c_uint32],
    ) -> int:
        unicast, _ = addresses[len(captures)]
        captures.append(now[0])
        adapters[0] = native._Adapter(
            AdapterName=_ADAPTER_NAME, FriendlyName="vEthernet (WSL)",
            Description="Hyper-V Virtual Ethernet Adapter", FirstUnicastAddress=ctypes.pointer(unicast),
        )
        return 0

    def read_switches() -> set[UUID]:
        if len(captures) == 1:
            entered.set()
            assert release.wait(5)
        return {UUID(_INTERFACE)}

    monkeypatch.setattr(native, "_native_get_addresses", lambda: read_table)
    monkeypatch.setattr(native, "_wsl_nat_interfaces", read_switches)
    monkeypatch.setattr(native, "_Observation", observe_wait)
    poller = native.WslAdapterPoller(max_age=5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        initial = pool.submit(native.query_wsl_adapter, 3.0 if wait_for_worker else 0.02, poller=poller)
        try:
            assert entered.wait(1)
            assert waiting.wait(1)
            if not wait_for_worker:
                with pytest.raises(native.WslAdapterPending):
                    initial.result(timeout=1)
            now[0] = 106.0
        finally:
            pending = native._pending
            release.set()
            assert pending is not None and pending.done.wait(1)
        if wait_for_worker:
            with pytest.raises(native.WslAdapterPending, match="table expired"):
                initial.result(timeout=1)
    assert native.query_wsl_adapter(2.0, poller=poller) == (True, "192.0.2.18")
    assert captures == [100.0, 106.0]


@pytest.mark.parametrize("retarget", [False, True])
def test_handoff_environment_reuses_a_late_observation_only_for_its_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retarget: bool,
) -> None:
    from agent_dispatch import install_paths, supervisor_handoff_environment

    monkeypatch.setattr(netinfo, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native, "_pending", None)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("AGENT_DISPATCH_HOST", raising=False)
    release = threading.Event()
    attempts: list[str] = []

    def observe() -> native._AdapterSnapshot:
        if not attempts:
            attempts.append("192.0.2.17")
            release.wait(5)
        else:
            attempts.append("192.0.2.18")
        return native._AdapterSnapshot(time.monotonic(), (True, attempts[-1]))

    def fast_wait(timeout: float, *, poller: native.WslAdapterPoller | None = None) -> tuple[bool, str | None]:
        budget = 0.02 if not release.is_set() else timeout
        return native.query_wsl_adapter(budget, poller=poller)

    monkeypatch.setattr(native, "_read_adapters", observe)
    monkeypatch.setattr(netinfo, "query_wsl_adapter", fast_wait)
    daemon = SimpleNamespace(_self_update_argv=[])
    prepare = supervisor_handoff_environment.prepare_handoff_environment
    try:
        with pytest.raises(native.WslAdapterPending):
            prepare(daemon, tmp_path, "generation", tmp_path / "first")
    finally:
        release.set()
        pending = native._pending
        assert pending is not None and pending.done.wait(1)
    env, _ = prepare(daemon, tmp_path, "generation", tmp_path / ("second" if retarget else "first"))
    assert env[install_paths.COORDINATOR_CONFIG_IDENTITY_ENV]
    assert attempts == (["192.0.2.17", "192.0.2.18"] if retarget else ["192.0.2.17"])


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows IP Helper ABI")
def test_windows_native_wsl_smoke_without_path(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get("AGENT_DISPATCH_RUN_WINDOWS_WSL_SMOKE") != "1":
        pytest.skip("requires an independently verified Windows WSL NAT fixture")
    expected = os.environ.get("AGENT_DISPATCH_WINDOWS_WSL_SMOKE_IPV4")
    assert expected, "set AGENT_DISPATCH_WINDOWS_WSL_SMOKE_IPV4 from an independent adapter query"
    monkeypatch.delenv("PATH", raising=False)
    start = time.monotonic()
    assert native.query_wsl_adapter(2.0) == (True, expected)
    assert time.monotonic() - start < 2.0
