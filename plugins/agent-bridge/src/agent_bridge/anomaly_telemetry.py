"""Content-free Bridge operational anomaly telemetry (buffered-retained only).

Emits rate-limited, closed-vocabulary ``bridge.anomaly.v1`` records (roster
staleness/watchdog restarts, HTTP 503 drops, transport/SSH carrier disconnects,
failed sends and session acquisitions) exclusively through the daemon's own
open ``BufferedSink`` (retained spool). Caller-scoped command routes and
unconfigured/synchronous sinks are never touched.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from process_telemetry.bridge_projection import offered_anomaly_fields, project_anomaly

from . import telemetry

if TYPE_CHECKING:
    from process_telemetry.buffer import BufferedSink

SOURCE = "agent-bridge"
SOURCE_SCHEMA = "bridge.anomaly.v1"
DEFAULT_COOLDOWN_SECONDS = 30.0

_cooldown_lock = threading.Lock()
_last_emitted: dict[tuple[str, str, str], float] = {}
_suppressed: dict[tuple[str, str, str], int] = {}


def _buffer() -> BufferedSink | None:
    """Return the active retained-spool BufferedSink, or None when unconfigured."""
    slot = telemetry._slot
    writer = getattr(slot, "_owned_buffer", None)
    if writer is None:
        return None
    try:
        from process_telemetry.buffer import BufferedSink
        from process_telemetry.configured_spool import _ConfiguredSpool
        from process_telemetry.retained_spool import RetainedSpool
    except ImportError:
        return None
    if (
        isinstance(writer, BufferedSink)
        and writer is slot.sink
        and getattr(writer, "closed", True) is False
        and isinstance(getattr(writer, "_sink", None), (_ConfiguredSpool, RetainedSpool))
    ):
        return writer
    return None


def emit(
    name: str,
    event: str,
    reason: str,
    *,
    kind: str = "anomaly",
    http_status: int | None = None,
    stale_seconds: int | None = None,
    retryable: bool | None = None,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    monotonic: Callable[[], float] | None = None,
) -> bool:
    """Offer one content-free Bridge anomaly to the local buffered retained sink."""
    writer = _buffer()
    if writer is None:
        return False
    raw: dict[str, Any] = {
        "kind": kind,
        "name": name,
        "event": event,
        "reason": reason,
    }
    if http_status is not None:
        raw["http_status"] = int(http_status)
    if stale_seconds is not None:
        raw["stale_seconds"] = max(0, min(86400, int(stale_seconds)))
    if retryable is not None:
        raw["retryable"] = bool(retryable)
    try:
        projected = project_anomaly(offered_anomaly_fields(raw))
    except ValueError:
        return False

    now = time.monotonic() if monotonic is None else float(monotonic())
    key = (name, event, reason)
    with _cooldown_lock:
        last = _last_emitted.get(key)
        if last is not None and cooldown_seconds > 0 and (now - last) < cooldown_seconds:
            _suppressed[key] = _suppressed.get(key, 0) + 1
            return False
        suppressed_count = _suppressed.get(key, 0)

    record: dict[str, Any] = {
        "source": SOURCE,
        "source_schema": SOURCE_SCHEMA,
        **projected,
    }
    if suppressed_count > 0:
        record["suppressed_count"] = suppressed_count
    try:
        if writer.offer(record) != "accepted":
            return False
    except Exception:
        return False

    with _cooldown_lock:
        _last_emitted[key] = now
        if suppressed_count > 0:
            remaining = _suppressed.get(key, 0) - suppressed_count
            if remaining > 0:
                _suppressed[key] = remaining
            else:
                _suppressed.pop(key, None)
    return True


def clear_cooldowns() -> None:
    """Reset in-process anomaly cooldowns (intended for tests)."""
    with _cooldown_lock:
        _last_emitted.clear()
        _suppressed.clear()
