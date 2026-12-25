"""Own the attestation channel and failed-start child until launch commits."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from typing import Any

from ..preference_attestation import prepare_launch, read_frame, verify_frame


async def spawn_attested(
    argv: list[str], cwd: str | None, env: dict[str, str] | None, spawn: Any,
    *, before_exec: Callable[[], None] | None = None,
) -> tuple[Any, dict[str, Any]]:
    args, child_env, expected, reader, writer = prepare_launch(argv, env, cwd)
    child = None
    reader.settimeout(30)
    try:
        child = await spawn(args, cwd, child_env, pass_fds=(writer.fileno(),))
        writer.close()
        frame = await asyncio.to_thread(read_frame, reader)
        receipt = verify_frame(frame, expected, child.pid)
        if before_exec is not None:
            before_exec()
        reader.sendall(b"\x01")
        return child, receipt
    except BaseException:
        # Closing the channel refuses exec; reap this launch's own child only.
        try:
            reader.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        reader.close()
        if child is not None:
            from .child_io import finish_stderr_capture
            from .host_custody import reap_child

            # Bounded even when a descendant holds the child's pipes; a v2
            # launch child's failure teardown then drains that descendant.
            await reap_child(child, terminate_grace=5)
            await finish_stderr_capture(child)
        raise
    finally:
        writer.close()
        reader.close()
