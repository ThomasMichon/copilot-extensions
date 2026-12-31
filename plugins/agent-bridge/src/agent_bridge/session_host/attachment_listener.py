"""One bounded native accept for an already registered Session Host grant."""

from __future__ import annotations

import asyncio
import math
import os
import stat
import sys
import threading
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import closing, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from zdd.private_protocol import Deadline, PrivateIPCError, Refusal, read_frame, write_frame

from .private_attachment import PrivateAttachment

if TYPE_CHECKING:
    from ..predecessor_runtime import RetainedChannel

async def serve_registered_attachment(
    owner: PrivateAttachment, address: Path, grant_token: str, *, timeout: float,
) -> None:
    """Accept only the registered peer and grant, never register over the wire."""
    if sys.platform != "linux" or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 5:
        raise PrivateIPCError(Refusal.UNAVAILABLE)
    from zdd.private_unix import UnixListener

    owner._check()
    grant = owner._grants.get(grant_token)
    if grant is None:
        raise PrivateIPCError(Refusal.AUTHORITY)
    parent = address.parent
    if not address.is_absolute() or parent.parent != owner._root or parent.resolve(strict=True) != parent:
        raise PrivateIPCError(Refusal.AUTHORITY)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PrivateIPCError(Refusal.AUTHORITY)
    loop = asyncio.get_running_loop()
    cancelled = threading.Event()
    deadline = Deadline(min(timeout, grant.deadline.remaining()), cancelled=cancelled)

    async def execute(channel: RetainedChannel) -> dict[str, object]:
        deadline.remaining()
        if owner._grants.get(grant_token) is not grant:
            raise PrivateIPCError(Refusal.AUTHORITY)
        return owner.execute(channel, {"grant": grant_token})

    try:
        with closing(UnixListener(address)) as listener:
            def exchange() -> None:
                with closing(listener.accept(deadline, expected=grant.peer)) as channel:
                    wire = read_frame(channel, deadline)
                    if wire != {"grant": grant_token}:
                        raise PrivateIPCError(Refusal.AUTHORITY)
                    channel.check_peer(deadline)
                    pending = asyncio.run_coroutine_threadsafe(execute(channel), loop)
                    try:
                        response = pending.result(timeout=deadline.remaining())
                    except FutureTimeout:
                        pending.cancel()
                        raise PrivateIPCError(Refusal.DEADLINE) from None
                    except BaseException:
                        pending.cancel()
                        raise
                    channel.check_peer(deadline)
                    write_frame(channel, response, deadline)

            worker = asyncio.create_task(asyncio.to_thread(exchange))
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                cancelled.set()
                with suppress(PrivateIPCError):
                    await worker
                raise
    finally:
        if owner._grants.get(grant_token) is grant:
            del owner._grants[grant_token]
