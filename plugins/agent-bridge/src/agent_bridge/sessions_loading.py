"""The retryable ``sessions_loading`` refusal of a passive cutover frontend.

A passive frontend refuses session requests until its predecessor exits (see
``deferred_cold_start``). That gap can outlast the ordinary 30 s drain grace,
so the refusal carries a stable code and ``Retry-After``, and clients retry it
for a longer window. Import-light: the CLI client and ``acp-connect`` use it.
"""

from __future__ import annotations

import json
import time
from typing import Any

SESSIONS_LOADING_CODE = "sessions_loading"
# Covers the observed routing-flip to predecessor-exit tail (p99 about 143 s).
SESSIONS_LOADING_WINDOW_S = 300.0
RETRY_AFTER_S = 1


def retry_delay(retry_after: str | None) -> float:
    """Seconds to wait before retrying, from a delta-seconds ``Retry-After``."""
    try:
        value = float(retry_after) if retry_after else float(RETRY_AFTER_S)
    except ValueError:
        value = float(RETRY_AFTER_S)
    return min(max(value, 0.25), 5.0)


def error_detail(exc: Any) -> tuple[Any, bool]:
    """``(detail, is_sessions_loading)`` from an HTTP error body; read/parse errors propagate."""
    payload = json.loads(exc.read().decode())
    return payload.get("detail", str(exc)), payload.get("code") == SESSIONS_LOADING_CODE


class LoadingRetry:
    """The bounded window for retrying ``sessions_loading`` refusals.

    A caller that disables restart retries (``grace <= 0``) gets no window.
    """

    def __init__(self, grace: float) -> None:
        self._window = max(grace, SESSIONS_LOADING_WINDOW_S) if grace > 0 else 0.0
        self._deadline: float | None = None

    @property
    def deadline(self) -> float | None:
        return self._deadline

    def next_delay(self, headers: Any) -> float | None:
        """The wait before the next attempt, or ``None`` once the window is spent."""
        now = time.monotonic()
        if self._deadline is None:
            self._deadline = now + self._window
        delay = retry_delay(headers.get("Retry-After") if headers is not None else None)
        return delay if now + delay < self._deadline else None
