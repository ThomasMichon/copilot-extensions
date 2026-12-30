"""Read-only Linux socket attribution for a selected Bridge worker."""

from __future__ import annotations

import ipaddress
import os
import re
import struct
from pathlib import Path

from zdd.routing import Endpoint

_MAX_TABLE_BYTES = 4 << 20
_MAX_FDS = 16384


def loopback_host(endpoint: Endpoint) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    host = endpoint.client_host
    address = ipaddress.ip_address(host)
    if (
        not address.is_loopback or "%" in host
        or (isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None)
    ):
        raise ValueError("native serving observation requires literal loopback")
    return address


def _listeners(proc: Path, port: int) -> list[tuple[int, bytes, int]]:
    listeners: list[tuple[int, bytes, int]] = []
    for version, filename in ((4, "tcp"), (6, "tcp6")):
        try:
            with (proc / "net" / filename).open("rb") as stream:
                data = stream.read(_MAX_TABLE_BYTES + 1)
        except FileNotFoundError:
            if version == 6:
                continue
            raise
        if not data or len(data) > _MAX_TABLE_BYTES:
            raise ValueError("native TCP listener table is unavailable")
        for line in data.decode("ascii").splitlines()[1:]:
            fields = line.split()
            local, separator, raw_port = fields[1].partition(":")
            if not separator or fields[3] != "0A" or int(raw_port, 16) != port:
                continue
            if not re.fullmatch(r"[A-Fa-f0-9]{8}" if version == 4 else r"[A-Fa-f0-9]{32}", local):
                raise ValueError("native TCP listener address is unavailable")
            packed = b"".join(struct.pack("=I", int(local[i:i + 8], 16)) for i in range(0, len(local), 8))
            listeners.append((version, packed, int(fields[9])))
    return listeners


def _could_receive(
    host: ipaddress.IPv4Address | ipaddress.IPv6Address, family: int, address: bytes,
) -> bool:
    if family == host.version:
        return address in (host.packed, bytes(len(host.packed)))
    if isinstance(host, ipaddress.IPv4Address) and family == 6:
        # procfs does not tell us whether a wildcard IPv6 socket is v6-only.
        mapped = ipaddress.IPv6Address(address).ipv4_mapped
        return address == bytes(16) or mapped in (host, ipaddress.IPv4Address(0))
    return False


def listener_inode(endpoint: Endpoint) -> int:
    """Return the unique loopback-compatible listener held by the advertised PID."""
    host = loopback_host(endpoint)
    if endpoint.pid is None or endpoint.pid <= 0:
        raise ValueError("native TCP listener owner is unavailable")
    proc = Path("/proc") / str(endpoint.pid)
    if not os.path.samestat((proc / "ns/net").stat(), Path("/proc/self/ns/net").stat()):
        raise ValueError("native TCP listener is outside the observer network namespace")
    try:
        listeners = [
            row for row in _listeners(proc, endpoint.port) if _could_receive(host, row[0], row[1])
        ]
    except IndexError:
        raise ValueError("native TCP listener table is incomplete") from None
    if len(listeners) != 1:
        raise ValueError("native TCP listener is absent or ambiguous")
    family, _, inode = listeners[0]
    if family != host.version or inode <= 0:
        raise ValueError("native TCP listener does not match the endpoint")
    with os.scandir(proc / "fd") as entries:
        for index, entry in enumerate(entries):
            if index >= _MAX_FDS:
                break
            try:
                if os.readlink(entry.path) == f"socket:[{inode}]":
                    return inode
            except FileNotFoundError:
                continue
    raise ValueError("native TCP listener is not owned by the serving PID")
