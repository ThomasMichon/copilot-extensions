"""Base exception type shared by standalone PR protocol drivers and write fences."""

from __future__ import annotations


class ProtocolError(RuntimeError):
    """Failure raised by a standalone protocol driver.

    ``transient`` marks network blips, timeouts, and 408/429/5xx statuses that
    a background poller may safely retry; 4xx/config/auth errors default to
    ``transient=False`` so callers fail fast.
    """

    def __init__(
        self,
        message: str,
        *,
        transient: bool = False,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.transient = transient
        self.http_status = http_status


__all__ = ["ProtocolError"]
