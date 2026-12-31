"""Resolve Windows application clients without borrowing another installation's route."""

from __future__ import annotations

import ctypes
from datetime import datetime, timedelta, timezone
import ipaddress
import os
import socket
import struct
import sys
from pathlib import Path
from typing import Any

from zdd import breadcrumb, routing

from . import rendezvous
from .config import CoordinatorStarting
from .install_paths import install_dir, legacy_install_dir
from .source_start import _path_name, _route_owner_state
from .windows_listener_birth import restricted_listener_birth


class OwnerUnresolved(ConnectionError):
    """Discovery could not establish an installation-owned endpoint."""


def reconcile_route(
    root: Path, run: Path, recover_empty: bool, source_recovery_table: dict[str, object] | None,
) -> str | None:
    try:
        route = selected_url(
            root, run, recover_empty=recover_empty, source_recovery_table=source_recovery_table,
        )
    except (OwnerUnresolved, CoordinatorStarting) as error:
        return str(error)
    print(f"agent-dispatch: coordinator reconciliation: {route or 'no live selected application route'}",
          file=sys.stderr, flush=True)
    return None


def _listener_pid(host: str, port: int) -> int | None:
    """Attribute a TCP listener without sending credentials to a candidate port."""
    if sys.platform != "win32":
        raise OwnerUnresolved("native TCP listener ownership requires Windows")
    from ctypes import wintypes as w

    address = ipaddress.ip_address(host.strip("[]"))
    ipv4 = address.version == 4
    family = socket.AF_INET if ipv4 else socket.AF_INET6
    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = [w.LPVOID, ctypes.POINTER(w.DWORD), w.BOOL, w.ULONG, w.ULONG, w.ULONG]
    query.restype = w.DWORD
    size = w.DWORD()
    for _ in range(4):
        if size.value > 16 * 1024 * 1024:
            break
        buf = ctypes.create_string_buffer(size.value) if size.value else None
        result = query(buf, ctypes.byref(size), False, family, 3, 0)  # OWNER_PID_LISTENER
        if result == 122:
            continue
        if result or buf is None or not 4 <= size.value <= len(buf):
            break
        raw = buf.raw
        count, = struct.unpack_from("<I", raw)
        stride = 24 if ipv4 else 56
        if count > (size.value - 4) // stride:
            break
        owners = []
        for i in range(count):
            offset = 4 + stride * i
            addr_offset, port_offset = (4, 8) if ipv4 else (0, 20)
            bound = raw[offset + addr_offset:offset + addr_offset + len(address.packed)]
            bound_port, = struct.unpack_from("!H", raw, offset + port_offset)
            if bound_port == port and (bound == address.packed or (address.is_loopback and not any(bound))):
                owners.append(struct.unpack_from("<I", raw, offset + stride - 4)[0])
        if len(owners) > 1 or 0 in owners:
            raise OwnerUnresolved("Windows TCP listener ownership is ambiguous")
        return owners[0] if owners else None
    raise OwnerUnresolved("Windows TCP listener ownership is unavailable")


def _unsettled(root: Path, recover_empty: bool = False) -> bool:
    if not os.path.lexists(breadcrumb.breadcrumb_path(root)):
        return False
    record = breadcrumb.read_breadcrumb(root)
    if record is None or breadcrumb.recovery_refusal(root, record):
        return True
    return breadcrumb.is_stale(record) and not (recover_empty and record.get("old") is None)


def _receipt_predates_reused_pid(receipt: rendezvous.Endpoint, stale: routing.Endpoint) -> bool:
    from zdd.diagnostics import process_start_time

    if (
        receipt.transport != "tcp" or receipt.pid != stale.pid or stale.pid is None
        or receipt.started_at is None
    ):
        return False
    try:
        host, port = receipt.tcp_host_port
        if port != stale.port or host.strip("[]") not in {stale.bind.strip("[]"), stale.client_host.strip("[]")}:
            return False
        birth = process_start_time(stale.pid)
        if birth is None or birth == stale.process_start_time or not birth.isdecimal():
            return False
        created = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=int(birth) // 10)
        written = datetime.fromisoformat(receipt.started_at)
        # Rendezvous timestamps have whole-second precision.
        return written.tzinfo is not None and written + timedelta(seconds=1) <= created
    except (OSError, OverflowError, TypeError, ValueError):
        return False


def _possible_incumbent(
    root: Path, run: Path, table: dict[str, Any] | None, *,
    recover_empty: bool = False, stale: routing.Endpoint | None = None,
) -> bool:
    if _unsettled(root, recover_empty):
        return True
    for key in ("active", "previous"):
        raw = (table or {}).get(key)
        if raw is not None:
            ep = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
            if ep is None or _route_owner_state(ep) not in {"dead", "reused"}:
                return True
    if os.path.lexists(rendezvous.endpoint_file(run)):
        receipt = rendezvous.read_endpoint(run)
        if receipt is not None and stale is not None and _receipt_predates_reused_pid(receipt, stale):
            return False
        return not receipt or not receipt.pid or rendezvous.pid_alive(receipt.pid)
    return False


def _also_claimed_by_legacy(legacy: Path, ep: routing.Endpoint) -> bool:
    table = routing.read_table(legacy, strict=True)
    active = (table or {}).get("active")
    if isinstance(active, dict) and (
        active.get("pid"), active.get("process_start_time")
    ) == (ep.pid, ep.process_start_time):
        return True
    receipt = rendezvous.read_endpoint(legacy / "run")
    return bool(receipt and receipt.pid == ep.pid and receipt.transport == "tcp"
                and receipt.tcp_host_port[1] == ep.port)


def _restricted_health_matches(
    route: str, raw: dict[str, Any], ep: routing.Endpoint, *, token: str | None,
) -> bool:
    from httpx import TransportError

    from .client_errors import DispatchError
    from .coordinator_observation import _local_health

    try:
        payload = _local_health(route, token=token, timeout=1.0)
    except TransportError:
        raise CoordinatorStarting(f"{route}: selected coordinator health is unavailable") from None
    except DispatchError:
        return False
    slot = payload.get("slot")
    return (
        payload.get("status") == "ok" and payload.get("version") == ep.version
        and isinstance(slot, dict) and slot.get("role") == "active"
        and type(slot.get("pid")) is int and slot["pid"] == ep.pid
        and slot.get("process_start_time") == ep.process_start_time
        and slot.get("active") == raw
    )


def selected_url(
    root: Path, run: Path, *, recover_empty: bool = False, client_observation: bool = False,
    token: str | None = None, source_recovery_table: dict[str, Any] | None = None,
) -> str | None:
    """None means no incumbent evidence. An unresolved incumbent blocks ordinary startup."""
    route = "selected application active.json"
    try:
        machine_app = _path_name((Path.home() / ".copilot-extensions" / "apps" / "agent-dispatch").resolve())
        legacy_root = _path_name(legacy_install_dir().resolve())
        root, run = _path_name(root.resolve()), _path_name(run.resolve())
        if root.is_relative_to(legacy_root) or run.is_relative_to(legacy_root):
            raise OwnerUnresolved("application discovery directories point into the legacy installation")
        legacy = legacy_root if (
            _path_name(install_dir().resolve()) == machine_app and not os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
        ) else None
        table = routing.read_table(root, strict=True)
        raw = (table or {}).get("active")
        stale = None
        if raw is not None:
            ep = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
            if (not ep or ep.pid is None or ep.pid <= 0 or type(raw.get("pid")) is not int
                    or type(raw.get("port")) is not int):
                raise OwnerUnresolved("invalid active coordinator receipt")
            # Only format a numeric address, never an untrusted URL from a receipt.
            host = ep.client_host
            if "%" in host:
                raise OwnerUnresolved("scoped coordinator address is unsupported")
            if not 0 < ep.port <= 65535 or not ep.process_start_time:
                raise OwnerUnresolved("incomplete active coordinator receipt")
            try:
                host = str(ipaddress.ip_address(host.strip("[]")))
            except ValueError:
                # The server binds the first stream address returned by getaddrinfo.
                addr = socket.getaddrinfo(host, ep.port, type=socket.SOCK_STREAM)[0][4][0]
                host = str(ipaddress.ip_address(addr))
            route = f"http://{routing.format_authority(host, ep.port)}"
            listener = _listener_pid(host, ep.port)
            state = _route_owner_state(ep)
            stale_source_owner = (
                not client_observation and source_recovery_table is not None
                and source_recovery_table == table
                and state in {"dead", "reused"}
            )
            if stale_source_owner and state == "reused":
                stale = ep
            if listener is not None and listener != ep.pid and not stale_source_owner:
                raise OwnerUnresolved("selected listener belongs to another process or generation")
            if listener == ep.pid and not stale_source_owner:
                restricted = (
                    client_observation and state == "unknown"
                    and restricted_listener_birth(ep.pid) == ep.process_start_time
                )
                if state != "matching" and not restricted:
                    raise OwnerUnresolved("selected listener belongs to another process or generation")
                if legacy is not None and _also_claimed_by_legacy(legacy, ep):
                    raise OwnerUnresolved("both installations claim the same coordinator")
                if restricted:
                    if not _restricted_health_matches(route, raw, ep, token=token):
                        raise OwnerUnresolved("restricted coordinator health did not confirm the selected owner")
                    unchanged = (
                        _listener_pid(host, ep.port) == ep.pid
                        and restricted_listener_birth(ep.pid) == ep.process_start_time
                    )
                else:
                    unchanged = _route_owner_state(ep) == "matching"
                if routing.read_table(root, strict=True) == table and unchanged:
                    return route
                raise OwnerUnresolved("selected coordinator changed during discovery")
            if state == "matching":
                raise CoordinatorStarting(f"{route}: selected coordinator has not started listening")
        elif not client_observation and source_recovery_table is not None and source_recovery_table == table:
            prior = source_recovery_table.get("previous")
            previous = routing.Endpoint.from_dict(prior) if isinstance(prior, dict) else None
            if previous is not None and _route_owner_state(previous) == "reused":
                stale = previous
        if legacy is not None and _possible_incumbent(legacy, legacy / "run", routing.read_table(legacy, strict=True)):
            raise OwnerUnresolved("legacy coordinator evidence does not own the selected application")
        if _possible_incumbent(root, run, table, recover_empty=recover_empty and raw is None, stale=stale):
            raise OwnerUnresolved("selected coordinator receipt does not confirm listener ownership")
        return None
    except CoordinatorStarting:
        raise
    except (ValueError, OSError, TypeError, AttributeError, RuntimeError, IndexError) as error:
        reason = str(error) if isinstance(error, OwnerUnresolved) else "invalid or unreadable owner evidence"
        raise OwnerUnresolved(
            f"{route}: {reason}; verify the selected installation and its Windows startup registration"
        ) from None
