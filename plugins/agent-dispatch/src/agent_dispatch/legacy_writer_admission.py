"""Cooperative operation admission for a writer transitioning from legacy custody."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from .queue_writer_epoch import WriterEpochRefused, enrollment_attempt_bytes

if TYPE_CHECKING:
    from zdd.private_protocol import Deadline


class FirstEnrollmentAdmission:
    """Reject new outer operations, then close the process's own drained handles."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._local = threading.local()
        self._active = 0
        self._attempt: str | None = None
        self._closing_thread: int | None = None
        self._settled = False

    @contextmanager
    def checkout(self) -> Iterator[None]:
        if getattr(self._local, "admitted", False):
            yield
            return
        with self._changed:
            if self._attempt is not None:
                raise WriterEpochRefused("legacy writer admission is fenced for first enrollment")
            self._active += 1
            self._local.admitted = True
        try:
            yield
        finally:
            with self._changed:
                self._local.admitted = False
                self._active -= 1
                self._changed.notify_all()

    def close_admission(self, attempt: str, deadline: Deadline, close_owned_handles: Callable[[], None]) -> None:
        from zdd.private_protocol import deadline_lock

        enrollment_attempt_bytes(attempt)
        if getattr(self._local, "admitted", False):
            raise WriterEpochRefused("first enrollment requires a bound attempt outside a writer operation")
        with deadline_lock(self._changed, deadline):
            if self._attempt is None:
                self._attempt = attempt
            if self._attempt != attempt:
                raise WriterEpochRefused("legacy writer is already fenced for a different enrollment")
            while self._active:
                self._changed.wait(timeout=deadline.wait_slice())
            deadline.remaining()
            if self._settled:
                return
            if self._closing_thread is not None:
                raise WriterEpochRefused("legacy writer handle closure needs owner reconciliation")
            self._closing_thread = threading.get_ident()
        try:
            close_owned_handles()
        except BaseException:
            # A failed callback may have closed some handles; never replay it.
            with self._changed:
                self._closing_thread = 0
            raise
        else:
            with self._changed:
                self._closing_thread = 0
                self._settled = True
        deadline.remaining()

    def require_closing(self) -> None:
        with self._changed:
            if self._closing_thread != threading.get_ident():
                raise WriterEpochRefused("legacy handles can only be fenced by their draining owner")

    def require_closed(self, attempt: str) -> None:
        with self._changed:
            if self._attempt != attempt or not self._settled:
                raise WriterEpochRefused("legacy writer closure has not settled for this enrollment")
