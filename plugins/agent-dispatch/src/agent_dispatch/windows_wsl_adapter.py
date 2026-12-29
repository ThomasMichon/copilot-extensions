"""Bounded Windows IP Helper observation of the WSL virtual Ethernet adapter."""

from __future__ import annotations

import ctypes
import ipaddress
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol, cast
from uuid import UUID

_WSL_ALIASES = frozenset({"vethernet (wsl)", "vethernet (wsl (hyper-v firewall))"})
_HYPER_V_DESCRIPTION = re.compile(r"hyper-v virtual ethernet adapter(?: #[1-9][0-9]*)?")
# Default NAT network IDs (plain and firewall), defined by Microsoft WSL in WslCoreNetworkingSupport.h.
_WSL_NAT_SWITCH_IDS = (
    UUID("b95d0c5e-57d4-412b-b571-18a81a16e005"),
    UUID("790e58b4-7939-4434-9358-89ae7ddbe87e"),
)
_VMSMP_PARAMETERS = r"SYSTEM\CurrentControlSet\Services\vmsmp\Parameters"
_HOST_HINT = "set AGENT_DISPATCH_HOST to the verified WSL adapter IPv4 address"
_ADDRESS_FLAGS = 0x0100 | 0x0002 | 0x0004 | 0x0008  # All interfaces, unicast only; no DNS servers.
_INITIAL_BUFFER_SIZE = 15 * 1024
_MAX_BUFFER_SIZE = 1024 * 1024
_ERROR_BUFFER_OVERFLOW = 111
_IP_DAD_STATE_PREFERRED = 4


class WslAdapterError(RuntimeError):
    """The native lookup could not establish whether the adapter is usable."""


class WslAdapterPending(WslAdapterError):
    """The handoff can poll the same observation on its next iteration."""


class _SocketAddress(ctypes.Structure):
    _fields_ = [("Address", ctypes.c_void_p), ("Length", ctypes.c_int)]


class _SockaddrIn(ctypes.Structure):
    _fields_ = [
        ("Family", ctypes.c_uint16),
        ("Port", ctypes.c_uint16),
        ("IPv4", ctypes.c_uint8 * 4),
        ("Padding", ctypes.c_uint8 * 8),
    ]


class _Unicast(ctypes.Structure):
    pass


class _Adapter(ctypes.Structure):
    pass


# The leading 64-bit union in both Win32 structures contains Length and Flags/IfIndex.
_Unicast._fields_ = [
    ("Alignment", ctypes.c_uint64),
    ("Next", ctypes.POINTER(_Unicast)),
    ("Address", _SocketAddress),
    ("PrefixOrigin", ctypes.c_int32),
    ("SuffixOrigin", ctypes.c_int32),
    ("DadState", ctypes.c_int32),
]
_Adapter._fields_ = [
    ("Alignment", ctypes.c_uint64),
    ("Next", ctypes.POINTER(_Adapter)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.POINTER(_Unicast)),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.c_void_p),
    ("DnsSuffix", ctypes.c_wchar_p),
    ("Description", ctypes.c_wchar_p),
    ("FriendlyName", ctypes.c_wchar_p),
]


class _AdapterQuery(Protocol):
    def __call__(
        self, family: int, flags: int, reserved: None, adapters: ctypes._Pointer[_Adapter],
        size: ctypes._Pointer[ctypes.c_uint32], /,
    ) -> int: ...


def _native_get_addresses() -> _AdapterQuery:
    if sys.platform != "win32":
        raise WslAdapterError("GetAdaptersAddresses is only available on Windows")
    try:
        get_addresses = ctypes.WinDLL("iphlpapi.dll", winmode=0x00000800).GetAdaptersAddresses
    except (OSError, AttributeError) as error:
        raise WslAdapterError(f"unable to load GetAdaptersAddresses: {error}") from error
    get_addresses.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.POINTER(_Adapter), ctypes.POINTER(ctypes.c_uint32),
    ]
    get_addresses.restype = ctypes.c_uint32
    return cast(_AdapterQuery, get_addresses)


@dataclass(frozen=True)
class _AdapterSnapshot:
    captured_at: float
    result: tuple[bool, str | None]

    def expired(self, max_age: float) -> bool:
        return time.monotonic() - self.captured_at > max_age


def _read_adapters() -> _AdapterSnapshot:
    get_addresses = _native_get_addresses()
    size = ctypes.c_uint32(_INITIAL_BUFFER_SIZE)
    for _ in range(3):
        allocated = size.value
        buffer = ctypes.create_string_buffer(allocated)
        adapters = ctypes.cast(buffer, ctypes.POINTER(_Adapter))
        code = get_addresses(socket.AF_INET, _ADDRESS_FLAGS, None, adapters, ctypes.pointer(size))
        if code == 0:
            captured_at = time.monotonic()
            return _AdapterSnapshot(captured_at, _find_wsl_ipv4(adapters))
        if code != _ERROR_BUFFER_OVERFLOW:
            raise WslAdapterError(f"GetAdaptersAddresses failed (Win32 error {code})")
        if not allocated < size.value <= _MAX_BUFFER_SIZE:
            raise WslAdapterError("GetAdaptersAddresses returned an invalid buffer size")
    raise WslAdapterError("GetAdaptersAddresses adapter table kept growing")


def _guid(text: object) -> UUID | None:
    if not isinstance(text, str):
        return None
    try:
        return UUID(text)
    except ValueError:
        return None


def _wsl_nat_interfaces() -> set[UUID]:
    if sys.platform != "win32":
        raise WslAdapterError(f"Hyper-V switch metadata is only available on Windows; {_HOST_HINT}")
    import winreg

    interfaces: set[UUID] = set()
    device_prefix = "\\device\\"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _VMSMP_PARAMETERS) as root:
        for switch_id in _WSL_NAT_SWITCH_IDS:
            try:
                switch = winreg.OpenKey(root, rf"SwitchList\{switch_id}")
            except FileNotFoundError:
                continue
            with switch:
                for index in range(winreg.QueryInfoKey(switch)[0]):
                    port = winreg.EnumKey(switch, index)
                    if _guid(port) is None:
                        continue
                    try:
                        with winreg.OpenKey(root, rf"NicList\{port}") as nic:
                            owner, owner_type = winreg.QueryValueEx(nic, "SwitchName")
                            device, device_type = winreg.QueryValueEx(nic, "DeviceGuid")
                    except FileNotFoundError:
                        continue
                    if owner_type != winreg.REG_SZ or _guid(owner) != switch_id:
                        continue
                    if device_type == winreg.REG_SZ and isinstance(device, str) and device.casefold().startswith(device_prefix):
                        interface = _guid(device[len(device_prefix):])
                        if interface is not None:
                            interfaces.add(interface)
    return interfaces


def _find_wsl_ipv4(adapters: ctypes._Pointer[_Adapter]) -> tuple[bool, str | None]:
    seen = False
    unrecognized: str | None = None
    unverified: str | None = None
    wsl_interfaces: set[UUID] | None = None
    while adapters:
        adapter = adapters.contents
        adapters = adapter.Next
        name = adapter.FriendlyName or ""
        alias = name.casefold()
        base, _, suffix = alias.rpartition(" ")
        known_alias = alias in _WSL_ALIASES or (
            base in _WSL_ALIASES and re.fullmatch(r"[1-9][0-9]*", suffix) is not None
        )
        hyper_v = _HYPER_V_DESCRIPTION.fullmatch((adapter.Description or "").casefold()) is not None
        if not (known_alias and hyper_v):
            if unrecognized is None and alias.startswith("vethernet (wsl"):
                unrecognized = name
            continue
        if wsl_interfaces is None:
            try:
                wsl_interfaces = _wsl_nat_interfaces()
            except OSError as error:
                raise WslAdapterError(f"unable to read Hyper-V switch ownership metadata: {error}; {_HOST_HINT}") from error
        interface = _guid((adapter.AdapterName or b"").decode("ascii", errors="replace"))
        if interface not in wsl_interfaces:
            if unverified is None:
                unverified = name
            continue
        seen = True
        addresses = adapter.FirstUnicastAddress
        while addresses:
            address = addresses.contents
            addresses = address.Next
            info = address.Address
            if not info.Address or info.Length < ctypes.sizeof(_SockaddrIn):
                continue
            if address.DadState != _IP_DAD_STATE_PREFERRED:
                continue
            sockaddr = ctypes.cast(info.Address, ctypes.POINTER(_SockaddrIn)).contents
            if sockaddr.Family != socket.AF_INET:
                continue
            ip = ipaddress.IPv4Address(bytes(sockaddr.IPv4))
            if not (ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved):
                return True, str(ip)
    if not seen:
        if unverified is not None:
            raise WslAdapterError(f"cannot verify WSL NAT switch ownership for adapter {unverified[:120]!r}; {_HOST_HINT}")
        if unrecognized is not None:
            raise WslAdapterError(f"unrecognized WSL virtual Ethernet adapter alias {unrecognized[:120]!r}; {_HOST_HINT}")
    return seen, None


@dataclass
class _Observation:
    owner: object | None
    done: threading.Event = field(default_factory=threading.Event)
    snapshot: _AdapterSnapshot | None = None
    error: Exception | None = None


@dataclass
class WslAdapterPoller:
    """One handoff's observation, retained only until it is consumed or expires."""

    max_age: float
    _owner: object = field(default_factory=object, init=False)
    _context: tuple[object, ...] | None = field(default=None, init=False)
    _pending: _Observation | None = field(default=None, init=False)

    def select(self, *context: object) -> None:
        with _lock:
            if context != self._context:
                self._context = context
                self._owner = object()
                self._pending = None


_lock = threading.Lock()
_pending: _Observation | None = None


def _observe(pending: _Observation) -> None:
    try:
        pending.snapshot = _read_adapters()
    except Exception as error:
        pending.error = error
    finally:
        pending.done.set()


def query_wsl_adapter(timeout: float, *, poller: WslAdapterPoller | None = None) -> tuple[bool, str | None]:
    """Return adapter presence and preferred IPv4, or report a bounded lookup failure."""
    global _pending
    deadline = time.monotonic() + timeout
    pending: _Observation | None
    while True:
        with _lock:
            owner = poller._owner if poller is not None else None
            retained = poller._pending if poller is not None else None
            if (
                poller is not None and retained is not None and retained.done.is_set()
                and retained.snapshot is not None and retained.snapshot.expired(poller.max_age)
            ):
                poller._pending = None
                retained = None
            if retained is not None:
                pending = retained
            else:
                pending = _pending
                if pending is None or pending.done.is_set():
                    if time.monotonic() >= deadline:
                        raise WslAdapterError(f"GetAdaptersAddresses timed out after {timeout:g}s")
                    pending = _Observation(owner)
                    # IP Helper is synchronous; share any stalled observation instead of spawning more.
                    threading.Thread(target=_observe, args=(pending,), daemon=True, name="dispatch-wsl-adapter").start()
                    _pending = pending
            if pending.owner is owner:
                if poller is not None:
                    poller._pending = pending
                break
            if poller is not None:
                raise WslAdapterPending("another Windows WSL adapter observation is still running")
        # A caller without a handoff may wait for a foreign worker, but not consume its result.
        if not pending.done.wait(max(0.0, deadline - time.monotonic())):
            raise WslAdapterError(f"GetAdaptersAddresses timed out waiting for another observation after {timeout:g}s")
    wait = 0.0 if retained is not None else max(0.0, deadline - time.monotonic())
    if not pending.done.wait(wait):
        if poller is not None:
            raise WslAdapterPending(f"GetAdaptersAddresses still pending after the {timeout:g}s probe allowance")
        raise WslAdapterError(f"GetAdaptersAddresses timed out after {timeout:g}s")
    if poller is not None:
        with _lock:
            if poller._pending is pending:
                poller._pending = None
    if pending.error is not None:
        raise WslAdapterError(str(pending.error)) from pending.error
    snapshot = pending.snapshot
    if snapshot is None:
        raise WslAdapterError("GetAdaptersAddresses returned no observation")
    if poller is not None and snapshot.expired(poller.max_age):
        raise WslAdapterPending("Windows WSL adapter table expired before handoff could use it")
    return snapshot.result
