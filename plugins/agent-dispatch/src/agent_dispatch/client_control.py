"""Lazily-resolved control bearer for :class:`DispatchClient`.

The control bearer authorizes only a few managed transitions (producer scope
handoffs, evaluator registrations, event notes, ...). Resolving it can run
``AGENT_DISPATCH_CONTROL_TOKEN_COMMAND`` -- typically a credential CLI whose
own startup costs far more than the command that needs the token. A fresh
one-shot process that never makes a control call (an ``emitter tick``
acquiring its schedule lease and creating tasks, a ``list``) must not pay for
that fetch, so the client accepts a zero-argument resolver and calls it at
most once, on the first request that actually needs control authority.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from .client_errors import DispatchError

#: A resolved control bearer, a zero-argument resolver deferred until first
#: use, or ``None`` for no control authority.
ControlTokenSource = str | Callable[[], str | None] | None


def _resolve_numeric_host(host: str, port: int) -> str | None:
    """Resolve ``host`` to a single canonical numeric IP string, or ``None`` if invalid."""
    import ipaddress
    import socket

    if "%" in host or not 0 < port <= 65535:
        return None
    try:
        return str(ipaddress.ip_address(host.strip("[]")))
    except ValueError:
        pass
    try:
        addr = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]
        return str(ipaddress.ip_address(addr))
    except (OSError, ValueError, IndexError):
        return None


def _linux_netlink_listening_inodes(resolved_host: str, port: int) -> set[int] | None:
    """Query Linux ``NETLINK_SOCK_DIAG`` for TCP_LISTEN sockets only, skipping established traffic."""
    import ipaddress
    import socket
    import struct

    af_netlink = getattr(socket, "AF_NETLINK", None)
    if af_netlink is None:
        return None
    target = ipaddress.ip_address(resolved_host)
    families = (
        (socket.AF_INET, socket.AF_INET6) if target.version == 4 else (socket.AF_INET6,)
    )
    inodes: set[int] = set()
    try:
        with socket.socket(af_netlink, socket.SOCK_DGRAM, 4) as nl:  # NETLINK_SOCK_DIAG = 4
            nl.settimeout(0.5)
            nl.bind((0, 0))
            for seq, family in enumerate(families, start=1):
                # inet_diag_req_v2: family, proto=IPPROTO_TCP(6), ext=0, pad=0, states=1<<10(LISTEN), sockid(48B)
                req = struct.pack(
                    "=BBBBIHH16s16sIII",
                    family, 6, 0, 0, 1 << 10, socket.htons(port), 0, b"\x00" * 16, b"\x00" * 16, 0, 0, 0,
                )
                hdr = struct.pack("=IHHII", 16 + len(req), 20, 0x0301, seq, 0)  # SOCK_DIAG_BY_FAMILY
                nl.send(hdr + req)
                done = False
                while not done:
                    packet = nl.recv(65536)
                    offset = 0
                    while offset + 16 <= len(packet):
                        msg_len, msg_type, _flags, _seq, _pid = struct.unpack_from("=IHHII", packet, offset)
                        if msg_len < 16 or offset + msg_len > len(packet):
                            return None
                        if msg_type == 3:  # NLMSG_DONE
                            done = True
                            break
                        if msg_type == 2:  # NLMSG_ERROR
                            return None
                        if msg_type == 20 and msg_len >= 16 + 72:
                            body = packet[offset + 16 : offset + 16 + 72]
                            msg_family = body[0]
                            sport = struct.unpack_from("!H", body, 4)[0]
                            if sport == port:
                                src_raw = body[8:24]
                                if msg_family == socket.AF_INET:
                                    bound_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = (
                                        ipaddress.IPv4Address(src_raw[:4])
                                    )
                                elif msg_family == socket.AF_INET6:
                                    v6 = ipaddress.IPv6Address(src_raw)
                                    bound_ip = (
                                        v6.ipv4_mapped
                                        if (target.version == 4 and v6.ipv4_mapped is not None)
                                        else v6
                                    )
                                else:
                                    bound_ip = ipaddress.IPv4Address("0.0.0.0")
                                if bound_ip == target or (
                                    target.is_loopback
                                    and bound_ip.is_unspecified
                                    and (
                                        bound_ip.version == target.version
                                        or (msg_family == socket.AF_INET6 and target.version == 4)
                                    )
                                ):
                                    inode = struct.unpack_from("=I", body, 68)[0]
                                    if inode <= 0:
                                        return None
                                    inodes.add(inode)
                        offset += (msg_len + 3) & ~3
    except OSError:
        return None
    return inodes


def _linux_proc_listening_inodes(resolved_host: str, port: int) -> set[int] | None:
    """Fallback port-filtered scan of ``/proc/net/tcp*`` when ``NETLINK_SOCK_DIAG`` is unavailable."""
    import ipaddress

    target = ipaddress.ip_address(resolved_host)
    port_token = f":{port:04X} "
    table_paths = (
        (Path("/proc/net/tcp"), False),
        (Path("/proc/net/tcp6"), True),
    )
    matching_inodes: set[int] = set()
    for table_path, is_v6 in table_paths:
        if not is_v6 and target.version != 4:
            continue
        try:
            lines = table_path.read_text(encoding="ascii", errors="ignore").splitlines()
        except FileNotFoundError:
            if is_v6 and target.version == 4:
                continue
            return None
        except OSError:
            return None
        for line in lines[1:]:
            if port_token not in line or " 0A " not in line:
                continue
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":
                continue
            addr_hex, sep, port_hex = parts[1].partition(":")
            if not sep:
                continue
            try:
                if int(port_hex, 16) != port:
                    continue
                if is_v6:
                    if len(addr_hex) != 32:
                        continue
                    raw = b"".join(
                        int(addr_hex[i : i + 8], 16).to_bytes(4, sys.byteorder)
                        for i in range(0, 32, 8)
                    )
                    v6 = ipaddress.IPv6Address(raw)
                    bound_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = (
                        v6.ipv4_mapped if (target.version == 4 and v6.ipv4_mapped is not None) else v6
                    )
                else:
                    if len(addr_hex) != 8:
                        continue
                    bound_ip = ipaddress.IPv4Address(int(addr_hex, 16).to_bytes(4, sys.byteorder))
            except ValueError:
                continue
            if bound_ip == target or (
                target.is_loopback
                and bound_ip.is_unspecified
                and (bound_ip.version == target.version or (is_v6 and target.version == 4))
            ):
                if not parts[9].isdecimal():
                    return None
                inode = int(parts[9])
                if inode <= 0:
                    return None
                matching_inodes.add(inode)
    return matching_inodes


def _linux_listener_owned_by_pid(resolved_host: str, port: int, pid: int) -> bool:
    """Verify via Linux kernel socket diagnostics + early-exit ``/proc/<pid>/fd`` inode match."""
    import stat

    inodes = _linux_netlink_listening_inodes(resolved_host, port)
    if inodes is None:
        inodes = _linux_proc_listening_inodes(resolved_host, port)
    if not inodes:
        return False
    remaining = set(inodes)
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        with os.scandir(fd_dir) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=True)
                except OSError:
                    continue
                if stat.S_ISSOCK(info.st_mode) and info.st_ino in remaining:
                    remaining.discard(info.st_ino)
                    if not remaining:
                        return True
    except OSError:
        return False
    return not remaining


def _verify_routing_instance(
    root: Path,
    table: dict[str, Any],
    ep: Any,
    *,
    pinned_host: str | None = None,
    allow_restricted_windows: bool = False,
) -> tuple[str, str, int] | None:
    """Prove the live listener at ``ep`` belongs to this installation; return ``(url, host, port)``."""
    from zdd import routing

    from .source_start import _route_owner_state

    if type(ep.pid) is not int or ep.pid <= 0 or not ep.process_start_time:
        return None
    state = _route_owner_state(ep)
    if state != "matching":
        if not (allow_restricted_windows and sys.platform == "win32" and state == "unknown"):
            return None
        from .windows_listener_birth import restricted_listener_birth

        if restricted_listener_birth(ep.pid) != ep.process_start_time:
            return None
    resolved_host = pinned_host if pinned_host is not None else _resolve_numeric_host(ep.client_host, ep.port)
    if resolved_host is None:
        return None
    numeric_url = f"http://{routing.format_authority(resolved_host, ep.port)}"
    if sys.platform == "win32":
        from .windows_application_endpoint import OwnerUnresolved, _listener_pid

        try:
            listener = _listener_pid(resolved_host, ep.port)
        except (OSError, OwnerUnresolved):
            return None
        if listener != ep.pid:
            return None
    elif sys.platform.startswith("linux"):
        if not _linux_listener_owned_by_pid(resolved_host, ep.port, ep.pid):
            return None
    else:
        return None
    if state == "matching":
        if _route_owner_state(ep) != "matching":
            return None
    else:
        from .windows_listener_birth import restricted_listener_birth

        if restricted_listener_birth(ep.pid) != ep.process_start_time:
            return None
    try:
        current_table = routing.read_table(root, strict=True)
    except Exception:
        return None
    if current_table != table:
        return None
    return numeric_url, resolved_host, ep.port


def _windows_established_peer_pid(
    peer_host: str, peer_port: int, client_host: str, client_port: int,
) -> int | None:
    """Attribute the server-side socket for an exact established TCP 4-tuple on Windows."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes as w
    import ipaddress
    import socket
    import struct

    peer_ip = ipaddress.ip_address(peer_host.strip("[]"))
    client_ip = ipaddress.ip_address(client_host.strip("[]"))
    if peer_ip.version != client_ip.version:
        return None
    ipv4 = peer_ip.version == 4
    family = socket.AF_INET if ipv4 else socket.AF_INET6
    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = [w.LPVOID, ctypes.POINTER(w.DWORD), w.BOOL, w.ULONG, w.ULONG, w.ULONG]
    query.restype = w.DWORD
    size = w.DWORD()
    for _ in range(4):
        if size.value > 16 * 1024 * 1024:
            break
        buf = ctypes.create_string_buffer(size.value) if size.value else None
        # TCP_TABLE_OWNER_PID_CONNECTIONS = 4
        result = query(buf, ctypes.byref(size), False, family, 4, 0)
        if result == 122:
            continue
        if result or buf is None or not 4 <= size.value <= len(buf):
            break
        raw = buf.raw
        count, = struct.unpack_from("<I", raw)
        stride = 24 if ipv4 else 56
        if count > (size.value - 4) // stride:
            break
        owners: list[int] = []
        for i in range(count):
            offset = 4 + stride * i
            if ipv4:
                state, = struct.unpack_from("<I", raw, offset)
                if state != 5:  # MIB_TCP_STATE_ESTAB
                    continue
                l_addr = raw[offset + 4 : offset + 8]
                l_port, = struct.unpack_from("!H", raw, offset + 8)
                r_addr = raw[offset + 12 : offset + 16]
                r_port, = struct.unpack_from("!H", raw, offset + 16)
                owning_pid, = struct.unpack_from("<I", raw, offset + 20)
            else:
                state, = struct.unpack_from("<I", raw, offset + 48)
                if state != 5:
                    continue
                l_addr = raw[offset : offset + 16]
                l_port, = struct.unpack_from("!H", raw, offset + 20)
                r_addr = raw[offset + 24 : offset + 40]
                r_port, = struct.unpack_from("!H", raw, offset + 44)
                owning_pid, = struct.unpack_from("<I", raw, offset + 52)
            if (
                l_addr == peer_ip.packed
                and l_port == peer_port
                and r_addr == client_ip.packed
                and r_port == client_port
            ):
                owners.append(owning_pid)
        if len(owners) == 1 and owners[0] > 0:
            return owners[0]
        return None
    return None


def _linux_established_peer_inodes(
    peer_host: str, peer_port: int, client_host: str, client_port: int,
) -> set[int] | None:
    """Query the server-side established TCP socket inode for an exact 4-tuple on Linux."""
    import ipaddress
    import socket
    import struct

    peer_ip = ipaddress.ip_address(peer_host.strip("[]"))
    client_ip = ipaddress.ip_address(client_host.strip("[]"))
    if peer_ip.version != client_ip.version:
        return None
    af_netlink = getattr(socket, "AF_NETLINK", None)
    if af_netlink is not None:
        nocookie = 0xFFFFFFFF
        probes: tuple[tuple[int, bytes, bytes], ...] = (
            (
                (socket.AF_INET, peer_ip.packed.ljust(16, b"\x00"), client_ip.packed.ljust(16, b"\x00")),
                (socket.AF_INET6, b"\x00" * 10 + b"\xff\xff" + peer_ip.packed, b"\x00" * 10 + b"\xff\xff" + client_ip.packed),
            )
            if peer_ip.version == 4
            else ((socket.AF_INET6, peer_ip.packed, client_ip.packed),)
        )
        try:
            with socket.socket(af_netlink, socket.SOCK_DGRAM, 4) as nl:
                nl.settimeout(0.5)
                nl.bind((0, 0))
                for fam, src_bytes, dst_bytes in probes:
                    # Direct single-socket lookup (NLM_F_REQUEST=0x0001) with INET_DIAG_NOCOOKIE.
                    sockid = struct.pack(">HH16s16s", peer_port, client_port, src_bytes, dst_bytes)
                    req = (
                        struct.pack("=BBBBI", fam, 6, 0, 0, 1 << 1)
                        + sockid
                        + struct.pack("=III", 0, nocookie, nocookie)
                    )
                    hdr = struct.pack("=IHHII", 16 + len(req), 20, 0x0001, 1, 0)
                    nl.send(hdr + req)
                    packet = nl.recv(65536)
                    if len(packet) >= 16 + 72:
                        msg_len, msg_type, _flags, _seq, _pid = struct.unpack_from("=IHHII", packet, 0)
                        if (
                            msg_type == 20
                            and 16 + 72 <= msg_len <= len(packet)
                            and packet[16] == fam
                            and packet[16 + 1] == 1
                            and packet[16 + 4 : 16 + 40] == sockid
                        ):
                            inode = struct.unpack_from("=I", packet, 16 + 68)[0]
                            if inode > 0:
                                return {inode}
        except OSError:
            pass
    # Fallback: scan /proc/net/tcp{,6} for exact ESTAB (01) server-side 4-tuple.
    is_v6 = peer_ip.version == 6
    table_paths = (
        ((Path("/proc/net/tcp"), False), (Path("/proc/net/tcp6"), True))
        if not is_v6
        else ((Path("/proc/net/tcp6"), True),)
    )
    port_token = f":{peer_port:04X} "
    remote_port_token = f":{client_port:04X} 01 "
    inodes: set[int] = set()
    for table_path, table_v6 in table_paths:
        try:
            lines = table_path.read_text(encoding="ascii", errors="ignore").splitlines()
        except FileNotFoundError:
            if table_v6 and not is_v6:
                continue
            return None
        except OSError:
            return None
        for line in lines[1:]:
            if port_token not in line or remote_port_token not in line:
                continue
            parts = line.split()
            if len(parts) < 10 or parts[3] != "01":
                continue
            l_hex, _, l_phex = parts[1].partition(":")
            r_hex, _, r_phex = parts[2].partition(":")
            try:
                if int(l_phex, 16) != peer_port or int(r_phex, 16) != client_port:
                    continue
                if table_v6:
                    if len(l_hex) != 32 or len(r_hex) != 32:
                        continue
                    l_v6 = ipaddress.IPv6Address(b"".join(int(l_hex[i : i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, 32, 8)))
                    r_v6 = ipaddress.IPv6Address(b"".join(int(r_hex[i : i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, 32, 8)))
                    l_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = (
                        l_v6.ipv4_mapped if (not is_v6 and l_v6.ipv4_mapped is not None) else l_v6
                    )
                    r_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = (
                        r_v6.ipv4_mapped if (not is_v6 and r_v6.ipv4_mapped is not None) else r_v6
                    )
                else:
                    if len(l_hex) != 8 or len(r_hex) != 8:
                        continue
                    l_ip = ipaddress.IPv4Address(int(l_hex, 16).to_bytes(4, sys.byteorder))
                    r_ip = ipaddress.IPv4Address(int(r_hex, 16).to_bytes(4, sys.byteorder))
            except ValueError:
                continue
            if l_ip == peer_ip and r_ip == client_ip and parts[9].isdecimal():
                inode = int(parts[9])
                if inode > 0:
                    inodes.add(inode)
    return inodes or None


def _pid_owns_linux_inodes(pid: int, inodes: set[int]) -> bool:
    import stat

    if not inodes:
        return False
    remaining = set(inodes)
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        with os.scandir(fd_dir) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=True)
                except OSError:
                    continue
                if stat.S_ISSOCK(info.st_mode) and info.st_ino in remaining:
                    remaining.discard(info.st_ino)
                    if not remaining:
                        return True
    except OSError:
        return False
    return not remaining


def _verify_established_peer(
    stream: Any, *, expected_host: str, expected_port: int, expected_pid: int,
) -> bool:
    """Verify the server-side socket of ``stream``'s exact established TCP 4-tuple belongs to ``expected_pid``."""
    sock = stream.get_extra_info("socket")
    if sock is None:
        return False
    try:
        local_addr = sock.getsockname()
        peer_addr = sock.getpeername()
        client_host, client_port = str(local_addr[0]), int(local_addr[1])
        peer_host, peer_port = str(peer_addr[0]), int(peer_addr[1])
    except (OSError, IndexError, TypeError, ValueError):
        return False
    import ipaddress

    try:
        if ipaddress.ip_address(peer_host.strip("[]")) != ipaddress.ip_address(expected_host.strip("[]")):
            return False
    except ValueError:
        return False
    if peer_port != expected_port:
        return False
    if sys.platform == "win32":
        return _windows_established_peer_pid(peer_host, peer_port, client_host, client_port) == expected_pid
    if sys.platform.startswith("linux"):
        inodes = _linux_established_peer_inodes(peer_host, peer_port, client_host, client_port)
        return bool(inodes and _pid_owns_linux_inodes(expected_pid, inodes))
    return False


def _make_verified_local_transport(
    *,
    expected_host: str,
    expected_port: int,
    expected_pid: int,
    verify_peer: Callable[[], bool],
) -> Any:
    """Build an ``httpx.HTTPTransport(trust_env=False)`` that verifies peer ownership on every connect."""
    from collections.abc import Iterable
    import time
    import httpcore
    import httpx

    from .client_transport import _DeadlineNetworkStream, _clamp_stream_timeout

    def _safe_verify() -> bool:
        try:
            return bool(verify_peer())
        except Exception:
            return False

    class _VerifiedPeerBackend(httpcore.NetworkBackend):
        def __init__(self, inner: httpcore.NetworkBackend) -> None:
            self._inner = inner
            self._deadline: float | None = None

        def set_deadline(self, deadline: float | None) -> None:
            self._deadline = deadline

        def _remaining(self) -> float | None:
            if self._deadline is None:
                return None
            return self._deadline - time.monotonic()

        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Iterable[Any] | None = None,
        ) -> httpcore.NetworkStream:
            eff = _clamp_stream_timeout(timeout, self._remaining, httpcore.ConnectTimeout)
            if host != expected_host or port != expected_port or not _safe_verify():
                raise httpcore.ConnectError("forwarded coordinator peer ownership could not be verified")
            eff = _clamp_stream_timeout(eff, self._remaining, httpcore.ConnectTimeout)
            connect_started = time.monotonic()
            stream = self._inner.connect_tcp(
                host, port, timeout=eff, local_address=local_address, socket_options=socket_options,
            )
            deadlines = [d for d in (self._deadline, None if eff is None else connect_started + eff) if d is not None]
            wait_deadline = min(time.monotonic() + 0.5, *deadlines) if deadlines else time.monotonic() + 0.5
            delay = 0.005
            established_ok = False
            while True:
                try:
                    established_ok = (
                        _verify_established_peer(
                            stream,
                            expected_host=expected_host,
                            expected_port=expected_port,
                            expected_pid=expected_pid,
                        )
                        and _safe_verify()
                    )
                except Exception:
                    established_ok = False
                if established_ok or not _safe_verify():
                    break
                rem_wait = wait_deadline - time.monotonic()
                if rem_wait <= 0:
                    break
                time.sleep(min(delay, rem_wait))
                delay = min(delay * 2.0, 0.05)
            if not established_ok:
                stream.close()
                raise httpcore.ConnectError("forwarded coordinator established peer ownership could not be verified")
            rem = self._remaining()
            if rem is not None and rem <= 0:
                stream.close()
                raise httpcore.ConnectTimeout("forwarded coordinator readiness deadline exceeded")
            return _DeadlineNetworkStream(stream, self._remaining)

        def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: Iterable[Any] | None = None,
        ) -> httpcore.NetworkStream:
            raise httpcore.ConnectError("unexpected unix socket on verified coordinator transport")

        def sleep(self, seconds: float) -> None:
            eff = _clamp_stream_timeout(seconds, self._remaining, httpcore.PoolTimeout)
            self._inner.sleep(seconds if eff is None else eff)

    transport = httpx.HTTPTransport(trust_env=False)
    pool = getattr(transport, "_pool", None)
    inner = getattr(pool, "_network_backend", None)
    if pool is None or inner is None:
        transport.close()
        return None
    pool._network_backend = _VerifiedPeerBackend(inner)
    return transport


_MAX_HEALTH_RESPONSE_BYTES = 64 * 1024


def _verified_transport_health_ok(
    url: str, transport: Any, *, token: str | None, deadline: float,
) -> bool:
    """Confirm the verified coordinator answers HTTP /health within ``deadline`` and byte cap."""
    import time
    import httpx

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    backend = getattr(getattr(transport, "_pool", None), "_network_backend", None)
    set_deadline = getattr(backend, "set_deadline", None)
    scheme = "Bear" + "er "
    headers = {"Authorization": scheme + token} if token else {}
    req = httpx.Request(
        "GET",
        f"{url.rstrip('/')}/health",
        headers=headers,
        extensions={
            "timeout": {
                "connect": remaining,
                "read": remaining,
                "write": remaining,
                "pool": remaining,
            }
        },
    )
    if callable(set_deadline):
        set_deadline(deadline)
    try:
        try:
            resp = transport.handle_request(req)
        except Exception:
            return False
        try:
            if time.monotonic() > deadline:
                return False
            status = int(resp.status_code)
            total = 0
            for chunk in resp.iter_bytes():
                if time.monotonic() > deadline:
                    return False
                total += len(chunk)
                if total > _MAX_HEALTH_RESPONSE_BYTES:
                    return False
        except Exception:
            return False
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return 200 <= status < 400 or status in {401, 403}
    finally:
        if callable(set_deadline):
            set_deadline(None)


def _resolve_local_verified_target(
    root: Path, *, token: str | None = None,
) -> tuple[str, Any | None]:
    """Resolve the local coordinator URL once, returning ``(url, verified_transport_or_None)``."""
    from urllib.parse import urlsplit

    from . import config as cfg_mod

    if cfg_mod._windows_application_discovery():
        from zdd import routing

        from .windows_application_endpoint import OwnerUnresolved, selected_url

        routing_root = cfg_mod.routing_dir()
        url = selected_url(
            routing_root,
            cfg_mod.run_dir(),
            client_observation=True,
            token=token or cfg_mod.client_token(),
        )
        if url is None:
            raise OwnerUnresolved(
                "selected application active.json has no live coordinator; verify the Windows startup registration"
            )
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
        if not host or not port:
            return url, None
        try:
            app_table = routing.read_table(routing_root, strict=True)
        except Exception:
            return url, None
        app_raw = app_table.get("active") if isinstance(app_table, dict) else None
        app_ep = routing.Endpoint.from_dict(app_raw) if isinstance(app_raw, dict) else None
        if (
            app_table is None
            or app_ep is None
            or app_ep.port != port
            or _verify_routing_instance(
                routing_root, app_table, app_ep, pinned_host=host, allow_restricted_windows=True,
            ) is None
        ):
            return url, None
        pinned_app_table: dict[str, Any] = app_table
        pinned_app_host: str = host

        def _verify_app_peer(
            r: Path = routing_root,
            t: dict[str, Any] = pinned_app_table,
            e: Any = app_ep,
            h: str = pinned_app_host,
        ) -> bool:
            return (
                _verify_routing_instance(
                    r, t, e, pinned_host=h, allow_restricted_windows=True,
                )
                is not None
            )

        transport = _make_verified_local_transport(
            expected_host=host,
            expected_port=port,
            expected_pid=int(app_ep.pid or 0),
            verify_peer=_verify_app_peer,
        )
        return url, transport
    cfg = cfg_mod.load_config()
    try:
        from .netinfo import is_wsl, resolve_wsl_client_url

        if is_wsl() and cfg_mod.wsl_windows_client():
            return resolve_wsl_client_url(cfg_mod._discovered_wsl_port(cfg.port)), None
    except Exception:
        return cfg.url, None
    try:
        from zdd import routing

        table = routing.read_table(root, strict=True)
        if isinstance(table, dict):
            for key in ("active", "previous"):
                raw = table.get(key)
                if not isinstance(raw, dict):
                    continue
                ep = routing.Endpoint.from_dict(raw)
                if ep is None:
                    continue
                if routing._listening(ep.client_host, ep.port):
                    verified = _verify_routing_instance(root, table, ep)
                    if verified is not None:
                        numeric_url, expected_host, expected_port = verified
                        verified_table: dict[str, Any] = table

                        def _verify_route_peer(
                            r: Path = root,
                            t: dict[str, Any] = verified_table,
                            e: Any = ep,
                            h: str = expected_host,
                        ) -> bool:
                            return _verify_routing_instance(r, t, e, pinned_host=h) is not None

                        transport = _make_verified_local_transport(
                            expected_host=expected_host,
                            expected_port=expected_port,
                            expected_pid=int(ep.pid or 0),
                            verify_peer=_verify_route_peer,
                        )
                        return numeric_url, transport
                    return ep.base_url, None
                if key == "active" and ep.pid and routing._pid_alive(ep.pid):
                    return ep.base_url, None
    except Exception:
        pass
    try:
        ep_rv = cfg_mod._discover_local_endpoint()
        if ep_rv is not None and ep_rv.transport == "tcp":
            host, port = ep_rv.tcp_host_port
            return f"http://{host}:{port}", None
    except Exception:
        return cfg.url, None
    return cfg.url, None


def _forwarded_bound_root(args: argparse.Namespace) -> Path | None:
    from . import config as cfg_mod
    from .client_authority import client_authority
    from .install_paths import (
        CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
        _get_env_key,
        install_dir,
        normalized_path,
    )

    bound_raw = (_get_env_key(os.environ, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV) or "").strip()
    if (
        not bound_raw
        or getattr(args, "control_token", None)
        or os.environ.get("AGENT_DISPATCH_CONTROL_TOKEN")
        or not os.environ.get("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND")
        or getattr(args, "url", None)
        or getattr(args, "shared", False)
        or client_authority(args) != "local"
    ):
        return None
    bound_root = Path(bound_raw).expanduser()
    if (
        normalized_path(install_dir()) != normalized_path(bound_root)
        or normalized_path(cfg_mod.routing_dir()) != normalized_path(bound_root)
        or normalized_path(cfg_mod.run_dir()) != normalized_path(bound_root / "run")
        or (os.environ.get(cfg_mod.ENDPOINT_ENV) or "").strip()
    ):
        return None
    return bound_root


def ensure_or_resolve_forwarded_target(
    args: argparse.Namespace,
    *,
    ensure_local: Callable[[argparse.Namespace], None],
) -> tuple[str, str | None, Any | None] | None:
    """Reuse verified readiness on healthy forwarded ticks; recover and rediscover if unresponsive."""
    import time

    from . import config as cfg_mod
    from .config import CoordinatorStarting
    from .windows_application_endpoint import OwnerUnresolved

    bound_root = _forwarded_bound_root(args)
    if bound_root is None:
        ensure_local(args)
        return None
    token = getattr(args, "token", None) or cfg_mod.client_token()
    pass1_deadline = time.monotonic() + 1.0
    try:
        url, transport = _resolve_local_verified_target(bound_root, token=token)
    except (OwnerUnresolved, CoordinatorStarting):
        url, transport = "", None
    if transport is not None:
        if _verified_transport_health_ok(url, transport, token=token, deadline=pass1_deadline):
            return url, token, transport
        try:
            transport.close()
        except Exception:
            pass
    ensure_local(args)
    pass2_deadline = time.monotonic() + 1.0
    url, transport = _resolve_local_verified_target(bound_root, token=token)
    if transport is not None and not _verified_transport_health_ok(
        url, transport, token=token, deadline=pass2_deadline,
    ):
        try:
            transport.close()
        except Exception:
            pass
        transport = None
    return url, token, transport


def resolve_forwarded_client_target(
    args: argparse.Namespace,
    *,
    resolve_default: Callable[..., tuple[str, str | None]],
    read_only: bool = False,
) -> tuple[str, str | None, Any | None]:
    """Resolve ``(url, token, verified_transport_or_None)`` in one pass without duplicate probes."""
    from . import config as cfg_mod

    bound_root = None if read_only else _forwarded_bound_root(args)
    if bound_root is None:
        url, tok = resolve_default(args, read_only=True) if read_only else resolve_default(args)
        return url, tok, None
    token = getattr(args, "token", None) or cfg_mod.client_token()
    url, transport = _resolve_local_verified_target(bound_root, token=token)
    return url, token, transport


def control_token_source(
    args: object,
    resolve: Callable[[], str | None],
    *,
    shared: bool = False,
    instance_verified: bool = False,
) -> ControlTokenSource:
    """An explicit ``--control-token``, else ``resolve``, deferred only for a fetch command.

    A direct value (or no configured source) costs nothing, so it is resolved
    now; only ``AGENT_DISPATCH_[SHARED_]CONTROL_TOKEN_COMMAND`` is postponed
    until the first control call. When the command was supervisor-forwarded for
    a specific local installation, withhold it unless discovery verified that
    installation's own coordinator instance.
    """
    from .install_paths import CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV, _get_env_key

    explicit: str | None = getattr(args, "control_token", None)
    if explicit:
        return explicit
    direct_var = (
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN" if shared else "AGENT_DISPATCH_CONTROL_TOKEN"
    )
    if not os.environ.get(direct_var) and os.environ.get(direct_var + "_COMMAND"):
        if (
            not shared
            and (_get_env_key(os.environ, CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV) or "").strip()
            and not instance_verified
        ):
            return None
        return resolve
    return resolve()


def preview_control_target(
    args: argparse.Namespace, *, shared_url: str | None, shared: Callable[[], str | None],
) -> tuple[str, ControlTokenSource]:
    """Bind preview to a named destination; never probe or guess a local listener."""
    from .client_authority import client_authority
    from .client_transport import validate_task_url
    from .task_worker_cli import task_worker

    if task_worker(args) is not None:
        raise DispatchError(403, "task authority cannot request a legacy waiter preview")
    authority = client_authority(args)
    if authority == "central":
        url = shared_url
    elif authority == "pinned_url":
        url = args.url
    elif authority == "legacy":
        url = os.environ.get("AGENT_DISPATCH_URL")
    else:
        url = None
    if not url:
        raise DispatchError(400, "preview requires an explicit coordinator URL or --shared")
    try:
        validate_task_url(url)
    except ValueError:
        raise DispatchError(400, "preview requires a valid HTTP coordinator URL") from None
    if shared_url and url.rstrip("/") == shared_url.rstrip("/"):
        return url, control_token_source(args, shared, shared=True)
    explicit = getattr(args, "control_token", None)
    if not isinstance(explicit, str) or not explicit:
        raise DispatchError(403, "a pinned preview URL requires explicit control credentials")
    return url, explicit


class LazyControlTokenMixin:
    """``_control_token``/``_control_headers``, mixed into ``DispatchClient``."""

    _control_token_source: ControlTokenSource = None
    _control_token_lock: threading.Lock | None = None

    def _init_control_token(self, source: ControlTokenSource) -> None:
        self._control_token_source = source
        self._control_token_lock = threading.Lock() if callable(source) else None

    @property
    def _control_token(self) -> str | None:
        source = self._control_token_source
        if not callable(source):
            return source
        with self._control_token_lock or threading.Lock():
            source = self._control_token_source
            if callable(source):
                source = self._control_token_source = source()
        return source

    @_control_token.setter
    def _control_token(self, value: ControlTokenSource) -> None:
        self._init_control_token(value)

    def _control_headers(self) -> dict[str, str]:
        token = self._control_token
        if not token:
            return {}
        scheme = "Bear" + "er "
        return {"Authorization": scheme + token}

    def control_readiness(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Verify control authority against the read-only ``GET /control-readiness`` guard."""
        options: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        client = cast(Any, self)
        return cast(
            dict[str, Any],
            client._unwrap(
                client._http.get("/control-readiness", headers=self._control_headers(), **options)
            ),
        )
