"""Tests for buffered-retained Bridge operational anomaly telemetry."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_bridge import anomaly_telemetry, telemetry
from process_telemetry.bridge_projection import (
    offered_anomaly_fields,
    offered_fields,
    project,
    project_anomaly,
)


def test_bridge_anomaly_projection_is_closed_and_keeps_v1_strict() -> None:
    raw = {
        "kind": "anomaly",
        "name": "roster",
        "event": "roster_stale",
        "reason": "watchdog_restart",
        "stale_seconds": 180,
        "suppressed_count": 3,
        "retryable": True,
        "session_id": "secret-session",
        "host": "private.internal",
    }
    projected = project_anomaly(offered_anomaly_fields(raw))
    assert projected == {
        "kind": "anomaly",
        "name": "roster",
        "event": "roster_stale",
        "reason": "watchdog_restart",
        "stale_seconds": 180,
        "suppressed_count": 3,
        "retryable": True,
    }
    assert "secret-session" not in json.dumps(projected)

    # Legacy bridge.lifecycle.v1 still rejects anomaly events.
    with pytest.raises(ValueError):
        project(offered_fields(raw))

    # Unknown reason / out-of-range HTTP status are rejected.
    with pytest.raises(ValueError):
        project_anomaly(offered_anomaly_fields({
            "kind": "error", "name": "http", "event": "http_503", "reason": "arbitrary_text",
        }))
    with pytest.raises(ValueError):
        project_anomaly(offered_anomaly_fields({
            "kind": "error", "name": "http", "event": "http_503",
            "reason": "roster_incomplete", "http_status": 200,
        }))


def test_anomaly_telemetry_emits_only_to_owned_buffered_sink_with_cooldown() -> None:
    anomaly_telemetry.clear_cooldowns()
    telemetry.clear_telemetry_sink()

    # Unconfigured -> no-op.
    assert anomaly_telemetry.emit("roster", "roster_stale", "watchdog_restart") is False

    # Synchronous legacy sink -> untouched (callerless anomalies require owned BufferedSink).
    sync_seen: list[dict[str, Any]] = []
    telemetry.set_telemetry_sink(sync_seen.append)
    assert anomaly_telemetry.emit("roster", "roster_stale", "watchdog_restart") is False
    assert sync_seen == []
    telemetry.clear_telemetry_sink()

    # Owned BufferedSink -> emits with cooldown and suppressed_count tracking.
    from threading import Event

    buffered_seen: list[dict[str, Any]] = []
    received_two = Event()

    def _sink(event: dict[str, Any]) -> None:
        buffered_seen.append(event)
        if len(buffered_seen) == 2:
            received_two.set()

    writer = telemetry.set_buffered_telemetry_sink(_sink)
    clock = [100.0]
    try:
        assert anomaly_telemetry.emit(
            "http", "http_503", "roster_incomplete",
            kind="error", http_status=503, retryable=True,
            cooldown_seconds=30.0, monotonic=lambda: clock[0],
        ) is True
        clock[0] = 110.0
        assert anomaly_telemetry.emit(
            "http", "http_503", "roster_incomplete",
            kind="error", http_status=503, retryable=True,
            cooldown_seconds=30.0, monotonic=lambda: clock[0],
        ) is False
        clock[0] = 120.0
        assert anomaly_telemetry.emit(
            "http", "http_503", "roster_incomplete",
            kind="error", http_status=503, retryable=True,
            cooldown_seconds=30.0, monotonic=lambda: clock[0],
        ) is False
        clock[0] = 135.0
        assert anomaly_telemetry.emit(
            "http", "http_503", "roster_incomplete",
            kind="error", http_status=503, retryable=True,
            cooldown_seconds=30.0, monotonic=lambda: clock[0],
        ) is True
        assert received_two.wait(timeout=5.0)
    finally:
        telemetry.clear_telemetry_sink()
        writer.join(timeout=5.0)

    assert len(buffered_seen) == 2
    assert buffered_seen[0]["source_schema"] == "bridge.anomaly.v1"
    assert buffered_seen[0]["event"] == "http_503"
    assert buffered_seen[0]["reason"] == "roster_incomplete"
    assert buffered_seen[0]["http_status"] == 503
    assert "suppressed_count" not in buffered_seen[0]
    assert buffered_seen[1]["suppressed_count"] == 2
