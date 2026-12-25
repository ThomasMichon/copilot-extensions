"""The Linux peer-uid lookup the v2 Host uses to filter connections.

Kept apart from ``host.py`` so the Host module stays within its size budget.
"""

from __future__ import annotations

import ipaddress
import socket
import struct
import sys
from typing import Any


_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLM_F_REQUEST = 1
_INET_DIAG_NOCOOKIE = 0xFFFFFFFF
_NLMSG_HEADER = struct.Struct("=IHHII")
_DIAG_REQUEST = struct.Struct("=BBBxI")
_DIAG_SOCKID = struct.Struct(">HH16s16s")
# nlmsghdr, then inet_diag_msg: 4 one-byte fields, the 48-byte socket id
# (36 address bytes, interface, 8-byte cookie), expires/rqueue/wqueue, uid.
_DIAG_UID_OFFSET = _NLMSG_HEADER.size + 4 + 48 + 12


def _diag_address(address: Any) -> tuple[int, bytes, int]:
    ip = ipaddress.ip_address(str(address[0]).split("%", 1)[0])
    port = int(address[1])
    if not 0 < port < 65536:
        raise ValueError("port")
    if isinstance(ip, ipaddress.IPv4Address):
        return socket.AF_INET, ip.packed + bytes(12), port
    return socket.AF_INET6, ip.packed, port


def _peer_uid(sockname: Any, peername: Any) -> int | None:
    """Linux: the uid owning the peer end of a TCP connection, else ``None``.

    One exact ``inet_diag`` lookup of the peer socket's 4-tuple. The kernel
    answers inside ``sendto``, in constant time, so an unauthenticated flood
    cannot make the Host walk the socket table. Any failure returns ``None``
    and the connection keeps only the normal pre-authentication bounds.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        family, peer_ip, peer_port = _diag_address(peername)
        own_family, own_ip, own_port = _diag_address(sockname)
        if family != own_family:
            return None
        sockid = _DIAG_SOCKID.pack(peer_port, own_port, peer_ip, own_ip)
        request = (
            _DIAG_REQUEST.pack(family, socket.IPPROTO_TCP, 0, 0xFFFFFFFF)
            + sockid
            + struct.pack("=III", 0, _INET_DIAG_NOCOOKIE, _INET_DIAG_NOCOOKIE)
        )
        header = _NLMSG_HEADER.pack(
            _NLMSG_HEADER.size + len(request), _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST, 1, 0,
        )
        with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_SOCK_DIAG) as diag:
            diag.setblocking(False)
            diag.sendto(header + request, (0, 0))
            reply = diag.recv(512)
        length, kind = struct.unpack_from("=IH", reply)
        if (kind != _SOCK_DIAG_BY_FAMILY or length > len(reply)
                or length < _DIAG_UID_OFFSET + 8):
            return None
        answered = reply[_NLMSG_HEADER.size + 4:_NLMSG_HEADER.size + 4 + _DIAG_SOCKID.size]
        if reply[_NLMSG_HEADER.size] != family or answered != sockid:
            return None
        uid, inode = struct.unpack_from("=II", reply, _DIAG_UID_OFFSET)
        # A peer that already closed is answered by a time-wait entry whose
        # uid the kernel reports as 0 and whose inode is 0: no real owner.
        return None if inode == 0 else int(uid)
    except (AttributeError, OSError, TypeError, ValueError, IndexError, struct.error):
        return None
