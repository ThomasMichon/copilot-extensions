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


def test_anomaly_telemetry_emits_only_to_retained_buffered_sink_with_cooldown(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anomaly_telemetry.clear_cooldowns()
    telemetry.clear_telemetry_sink()

    # Unconfigured -> no-op.
    assert anomaly_telemetry.emit("roster", "roster_stale", "watchdog_restart") is False

    # Synchronous legacy sink -> untouched.
    sync_seen: list[dict[str, Any]] = []
    telemetry.set_telemetry_sink(sync_seen.append)
    assert anomaly_telemetry.emit("roster", "roster_stale", "watchdog_restart") is False
    assert sync_seen == []
    telemetry.clear_telemetry_sink()

    # Arbitrary non-retained BufferedSink -> untouched (retained-only boundary).
    custom_seen: list[dict[str, Any]] = []
    custom_writer = telemetry.set_buffered_telemetry_sink(custom_seen.append)
    try:
        assert anomaly_telemetry.emit("roster", "roster_stale", "watchdog_restart") is False
    finally:
        telemetry.clear_telemetry_sink()
        custom_writer.join(timeout=5.0)
    assert custom_seen == []

    # RetainedSpool-backed BufferedSink -> emits with cooldown, suppressed_count, and full-buffer recovery.
    from pathlib import Path

    bucket = Path(tmp_path) / "buckets"
    (bucket / "retained").mkdir(parents=True)
    spool = telemetry.make_retained_spool_sink(bucket)
    writer = telemetry.set_buffered_telemetry_sink(spool, capacity=8, batch_size=1)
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
        # Simulate a full/rejected offer: must return False without advancing cooldown or clearing suppressed_count.
        def _reject_full(event: dict[str, Any]) -> str:
            return "full"

        monkeypatch.setattr(writer, "offer", _reject_full)
        clock[0] = 135.0
        assert anomaly_telemetry.emit(
            "http", "http_503", "roster_incomplete",
            kind="error", http_status=503, retryable=True,
            cooldown_seconds=30.0, monotonic=lambda: clock[0],
        ) is False
        # Once buffer recovers, the next call emits immediately and preserves suppressed_count == 2.
        monkeypatch.undo()
        clock[0] = 136.0
        assert anomaly_telemetry.emit(
            "http", "http_503", "roster_incomplete",
            kind="error", http_status=503, retryable=True,
            cooldown_seconds=30.0, monotonic=lambda: clock[0],
        ) is True
        import time as _time
        deadline = _time.monotonic() + 5.0
        target = bucket / "retained" / "agent-bridge-telemetry.jsonl"
        while _time.monotonic() < deadline:
            if target.exists() and len([ln for ln in target.read_text(encoding="utf-8").splitlines() if ln.strip()]) >= 2:
                break
            _time.sleep(0.05)
    finally:
        telemetry.clear_telemetry_sink()
        writer.join(timeout=5.0)

    target = bucket / "retained" / "agent-bridge-telemetry.jsonl"
    buffered_seen = [json.loads(ln) for ln in target.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(buffered_seen) == 2
    assert buffered_seen[0]["source_schema"] == "bridge.anomaly.v1"
    assert buffered_seen[0]["event"] == "http_503"
    assert buffered_seen[0]["reason"] == "roster_incomplete"
    assert buffered_seen[0]["http_status"] == 503
    assert "suppressed_count" not in buffered_seen[0]
    assert buffered_seen[1]["suppressed_count"] == 2
