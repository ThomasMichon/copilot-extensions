"""Near-side endpoints for a held SSH forward."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from agent_procutil.command_pipe import CommandPipe

from .redaction import redacted_call

_SOCKET_NAME = "s"
_MAX_ADDRESS_BYTES = 103  # sun_path[104] on Darwin, including the terminator


@dataclass(frozen=True)
class TcpEndpoint:
    host: str
    port: int

    async def connect(
        self, loop: asyncio.AbstractEventLoop, protocol: Callable[[], asyncio.Protocol],
    ) -> tuple[asyncio.Transport, asyncio.BaseProtocol]:
        return await loop.create_connection(protocol, self.host, self.port)


def _directory_is_owned(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) and st.st_uid == _uid() and stat.S_IMODE(st.st_mode) == 0o700


def _uid() -> int:
    get_uid = getattr(os, "geteuid", None)
    if not callable(get_uid):
        raise ConnectionError("Private Unix forward is unsupported on this platform")
    return int(get_uid())


def _directory_id(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _trusted_temporary_root() -> Path:
    for candidate in (Path(tempfile.gettempdir()), Path("/tmp")):
        try:
            root = candidate.resolve(strict=True)
            if len(os.fsencode(root / "sf-xxxxxxxx" / _SOCKET_NAME)) > _MAX_ADDRESS_BYTES:
                continue
            if any(character in str(root) for character in ":\\\n\r"):
                continue
            for path in (root, *root.parents):
                st = path.stat()
                if (
                    not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, _uid())
                    or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX)
                ):
                    break
            else:
                return root
        except (OSError, RuntimeError):
            continue
    raise ConnectionError("No trusted short directory for a private SSH forward")


@dataclass(eq=False)
class _SocketLease:
    directory: Path = field(repr=False)
    fd: int = field(repr=False)
    birth: tuple[int, int] = field(repr=False)
    stamp: tuple[int, int, int] | None = field(default=None, repr=False)
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    caller_owned: CommandPipe | None = field(default=None, repr=False)
    admitted: bool = False

    @classmethod
    def allocate(cls) -> _SocketLease:
        directory_flag = getattr(os, "O_DIRECTORY", None)
        nofollow_flag = getattr(os, "O_NOFOLLOW", None)
        if os.name != "posix" or not isinstance(directory_flag, int) or not isinstance(nofollow_flag, int):
            raise ConnectionError("Private Unix forward is unsupported on this platform")
        directory = Path(tempfile.mkdtemp(prefix="sf-", dir=_trusted_temporary_root()))
        fd = os.open(directory, os.O_RDONLY | directory_flag | nofollow_flag)
        lease = cls(directory, fd, _directory_id(os.fstat(fd)))
        try:
            lease.check_directory()
            if len(os.fsencode(lease.path)) > _MAX_ADDRESS_BYTES:
                raise ConnectionError("Private Unix forward address exceeds its bound")
        except BaseException:
            os.close(fd)
            raise
        return lease

    @property
    def path(self) -> Path:
        return self.directory / _SOCKET_NAME

    def check_directory(self) -> None:
        current = self.directory.lstat()
        if not _directory_is_owned(current) or _directory_id(current) != self.birth:
            raise ConnectionError("Private SSH forward directory changed")

    def probe_identity(self) -> tuple[int, int, int]:
        self.check_directory()
        st = os.stat(_SOCKET_NAME, dir_fd=self.fd, follow_symlinks=False)
        if (
            not stat.S_ISSOCK(st.st_mode) or st.st_uid != _uid()
            or st.st_nlink != 1 or st.st_mode & 0o077
        ):
            raise ConnectionError("Private SSH forward socket failed admission")
        identity = st.st_dev, st.st_ino, st.st_ctime_ns
        if self.stamp is not None and identity != self.stamp:
            raise ConnectionError("Private SSH forward socket changed")
        return identity

    def require_live(self) -> None:
        if not self.admitted or not self.process_alive():
            raise ConnectionError("Private SSH forward generation is not live")
        self.probe_identity()

    def process_alive(self) -> bool:
        if self.caller_owned is not None:
            return self.caller_owned.process is not None and not self.caller_owned.exited()
        return self.process is not None and self.process.returncode is None

    def dispose(self, *, settled_process: bool) -> None:
        self.check_directory()
        try:
            stamp = self.probe_identity()
        except FileNotFoundError:
            pass
        else:
            if self.stamp is None and not settled_process:
                raise ConnectionError("Private SSH forward has an unrecognized socket")
            # An unstamped socket can appear after the last probe. Only a
            # settled process in this private directory can account for it.
            self.stamp = stamp
            self.probe_identity()
            os.unlink(_SOCKET_NAME, dir_fd=self.fd)
        self.directory.rmdir()
        os.close(self.fd)


@dataclass(frozen=True)
class UnixEndpoint:
    """A capability for one admitted generation, not a reusable socket name."""

    _lease: _SocketLease = field(repr=False)

    async def connect(
        self, loop: asyncio.AbstractEventLoop, protocol: Callable[[], asyncio.Protocol],
    ) -> tuple[asyncio.Transport, asyncio.BaseProtocol]:
        return await redacted_call(
            True, "private forward connect", self._connect(loop, protocol),
        )

    async def _connect(
        self, loop: asyncio.AbstractEventLoop, protocol: Callable[[], asyncio.Protocol],
    ) -> tuple[asyncio.Transport, asyncio.BaseProtocol]:
        transport: asyncio.Transport | None = None
        try:
            self._lease.require_live()
            create_unix_connection = getattr(loop, "create_unix_connection", None)
            if not callable(create_unix_connection):
                raise ConnectionError("Private Unix sockets are unsupported")
            endpoint = cast(
                tuple[asyncio.Transport, asyncio.BaseProtocol],
                await create_unix_connection(protocol, self._lease.path),
            )
            transport, _ = endpoint
            self._lease.require_live()
            return endpoint
        except (OSError, ValueError):
            if transport is not None:
                transport.abort()
            raise ConnectionError("Private SSH forward endpoint unavailable") from None
