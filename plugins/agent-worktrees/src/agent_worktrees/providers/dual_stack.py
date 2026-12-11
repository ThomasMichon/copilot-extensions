"""Bounded RFC 8305-style dual-stack socket dialer for HTTPS observation clients.

Python's ``socket.create_connection`` tries every ``getaddrinfo`` entry
sequentially with the full socket timeout. On hosts where a dual-stack target
publishes an unrouted IPv6 ``AAAA`` record (such as WSL2 reaching
``dev.azure.com``), each HTTPS call otherwise blocks for the entire per-request
timeout before falling back to IPv4. Interleaving address families and starting
the alternate family after a short stagger preserves IPv6 preference when
reachable while avoiding multi-second stalls on blackholed IPv6 routes.
"""

from __future__ import annotations

import errno
import os
import select
import socket
import time
from collections.abc import Callable
from typing import Any

_WSAEWOULDBLOCK = 10035
_IN_PROGRESS_ERRNOS = frozenset({
    errno.EINPROGRESS,
    errno.EWOULDBLOCK,
    errno.EAGAIN,
    _WSAEWOULDBLOCK,
})
_DEFAULT_STAGGER_SECONDS = 0.25


def interleave_addrinfo(infos: list[Any]) -> list[Any]:
    """Order ``getaddrinfo`` entries alternating IPv6 and IPv4 (RFC 8305 §4)."""
    if len(infos) <= 1:
        return list(infos)
    ipv6 = [entry for entry in infos if entry[0] == socket.AF_INET6]
    ipv4 = [entry for entry in infos if entry[0] == socket.AF_INET]
    other = [
        entry for entry in infos
        if entry[0] not in (socket.AF_INET6, socket.AF_INET)
    ]
    if not ipv6 or not ipv4:
        return list(infos)
    first, second = (ipv6, ipv4) if infos[0][0] == socket.AF_INET6 else (ipv4, ipv6)
    ordered: list[Any] = []
    for index in range(max(len(first), len(second))):
        if index < len(first):
            ordered.append(first[index])
        if index < len(second):
            ordered.append(second[index])
    ordered.extend(other)
    return ordered


def _restore_timeout(sock: socket.socket, timeout: float | None) -> None:
    if timeout is None:
        sock.setblocking(True)
    else:
        sock.settimeout(timeout)


def _close_all(sockets: list[socket.socket]) -> None:
    for sock in sockets:
        try:
            sock.close()
        except OSError:
            pass


def connect_dual_stack(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
    source_address: tuple[str, int] | None = None,
    *,
    stagger: float = _DEFAULT_STAGGER_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> socket.socket:
    """Connect to ``address`` with staggered dual-stack fallback within ``timeout``."""
    resolved_timeout: float | None = (
        socket.getdefaulttimeout()
        if timeout is socket._GLOBAL_DEFAULT_TIMEOUT  # type: ignore[attr-defined]
        else timeout
    )
    deadline = None if resolved_timeout is None else clock() + resolved_timeout
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")
    if deadline is not None and clock() >= deadline:
        raise TimeoutError("timed out")

    families = {entry[0] for entry in infos}
    if not ({socket.AF_INET, socket.AF_INET6} <= families):
        last_err: OSError | None = None
        for af, socktype, proto, _canon, sa in infos:
            single_remaining = None if deadline is None else deadline - clock()
            if single_remaining is not None and single_remaining <= 0:
                raise TimeoutError("timed out")
            single_sock: socket.socket | None = None
            try:
                single_sock = socket.socket(af, socktype, proto)
                if single_remaining is not None:
                    single_sock.settimeout(single_remaining)
                if source_address is not None:
                    single_sock.bind(source_address)
                single_sock.connect(sa)
                if deadline is not None and clock() >= deadline:
                    single_sock.close()
                    raise TimeoutError("timed out")
                _restore_timeout(single_sock, resolved_timeout)
                return single_sock
            except TimeoutError:
                if single_sock is not None:
                    try:
                        single_sock.close()
                    except OSError:
                        pass
                raise
            except OSError as exc:
                last_err = exc
                if single_sock is not None:
                    try:
                        single_sock.close()
                    except OSError:
                        pass
        if last_err is not None:
            raise last_err
        raise OSError("unable to connect")

    ordered = interleave_addrinfo(infos)
    pending: list[socket.socket] = []
    last_error: OSError | None = None
    index = 0
    next_start = clock()

    try:
        while index < len(ordered) or pending:
            now = clock()
            while index < len(ordered) and (not pending or now >= next_start):
                if deadline is not None and clock() >= deadline:
                    raise TimeoutError("timed out")
                af, socktype, proto, _canon, sa = ordered[index]
                index += 1
                next_start = now + stagger
                sock: socket.socket | None = None
                try:
                    sock = socket.socket(af, socktype, proto)
                    sock.setblocking(False)
                    if source_address is not None:
                        sock.bind(source_address)
                    err = sock.connect_ex(sa)
                except OSError as exc:
                    last_error = exc
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
                    continue
                if err == 0:
                    if deadline is not None and clock() >= deadline:
                        sock.close()
                        raise TimeoutError("timed out")
                    _close_all(pending)
                    pending.clear()
                    _restore_timeout(sock, resolved_timeout)
                    return sock
                if err in _IN_PROGRESS_ERRNOS:
                    pending.append(sock)
                else:
                    last_error = OSError(err, os.strerror(err))
                    try:
                        sock.close()
                    except OSError:
                        pass

            if not pending:
                break

            now = clock()
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - now
                if remaining <= 0:
                    raise TimeoutError("timed out")
            wait: float | None = remaining
            if index < len(ordered):
                until_next = max(0.0, next_start - now)
                wait = until_next if wait is None else min(wait, until_next)

            _, writable, errored = select.select([], pending, pending, wait)
            if deadline is not None and clock() >= deadline:
                raise TimeoutError("timed out")
            ready: list[socket.socket] = []
            seen: set[int] = set()
            for sock in (*writable, *errored):
                if id(sock) not in seen:
                    seen.add(id(sock))
                    ready.append(sock)
            for sock in ready:
                if sock not in pending:
                    continue
                err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                pending.remove(sock)
                if err == 0:
                    _close_all(pending)
                    pending.clear()
                    _restore_timeout(sock, resolved_timeout)
                    return sock
                last_error = OSError(err, os.strerror(err))
                try:
                    sock.close()
                except OSError:
                    pass
    except BaseException:
        _close_all(pending)
        raise

    if last_error is not None:
        raise last_error
    raise OSError("unable to connect")
