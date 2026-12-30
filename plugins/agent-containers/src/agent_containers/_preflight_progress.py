"""Bounded per-stage preflight timing and stderr progress reporting for ``agent-containers``."""

from __future__ import annotations

import io
import logging
import os
import select
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TextIO

log = logging.getLogger("agent-containers")

_PROGRESS_ENV = "AGENT_CONTAINERS_PREFLIGHT_PROGRESS"
_DEFAULT_SLOW_STAGE_S = 2.0


def _write_progress_bounded(stream: TextIO, line: str) -> None:
    """Write one progress line without ever blocking on an unread pipe or spawning threads."""
    fd: int | None = None
    try:
        fd = stream.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        fd = None

    is_pipe = False
    if fd is not None:
        try:
            is_pipe = stat.S_ISFIFO(os.fstat(fd).st_mode)
        except OSError:
            is_pipe = False

    if is_pipe:
        if sys.platform == "win32" or fd is None:
            # Windows lacks non-blocking anonymous-pipe readiness probes; skip unread
            # pipes rather than risking a blocked thread holding stderr's lock.
            return
        try:
            _, writable, _ = select.select([], [fd], [], 0.0)
        except (OSError, ValueError):
            return
        if not writable:
            return
        try:
            os.write(fd, line.encode("utf-8", errors="replace"))
        except OSError:
            pass
        return

    try:
        stream.write(line)
        stream.flush()
    except OSError:
        pass


class PreflightTimer:
    """Measure serial preflight stages and surface bounded stderr progress without touching stdout."""

    def __init__(
        self,
        target: str,
        operation: str,
        *,
        emit_stderr: bool = False,
        slow_stage_s: float = _DEFAULT_SLOW_STAGE_S,
        stream: TextIO | None = None,
    ) -> None:
        self.target = target
        self.operation = operation
        self.emit_stderr = emit_stderr or os.environ.get(_PROGRESS_ENV) == "1"
        self.slow_stage_s = max(0.0, slow_stage_s)
        self._stream = stream
        self._started = time.monotonic()
        self.stages_ms: dict[str, int] = {}

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = time.monotonic()
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            elapsed_s = max(0.0, time.monotonic() - t0)
            self.stages_ms[name] = int(round(elapsed_s * 1000))
            if self.emit_stderr and (elapsed_s >= self.slow_stage_s or os.environ.get(_PROGRESS_ENV) == "1"):
                total_s = max(0.0, time.monotonic() - self._started)
                status = "failed" if failed else "ok"
                out = self._stream if self._stream is not None else sys.stderr
                line = (
                    f"[agent-containers] preflight {self.operation} {self.target}: "
                    f"{name}={status} ({elapsed_s:.2f}s, total {total_s:.2f}s)\n"
                )
                _write_progress_bounded(out, line)

    def summary(self) -> str:
        total_ms = int(round(max(0.0, time.monotonic() - self._started) * 1000))
        parts = [f"{key}={value}ms" for key, value in self.stages_ms.items()]
        parts.append(f"total={total_ms}ms")
        return " ".join(parts)

    def log_summary(self, *, result: str = "ok") -> None:
        log.info(
            "Container preflight timing: op=%s target=%s result=%s %s",
            self.operation,
            self.target,
            result,
            self.summary(),
        )

    @contextmanager
    def track(self) -> Iterator[None]:
        """Log ``result=ok`` only if the entire operation completes, else ``result=error``."""
        try:
            yield
        except BaseException:
            self.log_summary(result="error")
            raise
        self.log_summary(result="ok")
