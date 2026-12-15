"""Regression tests for represented live-session memory bounds and orphan pruning."""

from __future__ import annotations

from pathlib import Path

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.live_backfill import HistoryBackfill
from agent_bridge.live_memory_bounds import (
    MAX_RAW_INPUT_STR_CHARS,
    MAX_REPRESENTED_TEXT_CHARS,
)
from agent_bridge.live_representation import LiveEventStore, translate_sdk_event


def test_event_log_max_events_preserves_monotonic_ids_and_bisect_reads() -> None:
    log = EventLog(session_id="bounded", telemetry_source="represented", max_events=5)
    for i in range(1, 13):
        log.append("agent_message", {"text": f"msg-{i}"})

    assert log.latest_id == 12
    assert [e.id for e in log.get_events()] == [8, 9, 10, 11, 12]
    assert [e.id for e in log.get_events(after=10)] == [11, 12]

    _cont, head, window = log.snapshot_window(after=9, limit=2)
    assert head == 12
    assert [e.id for e in window] == [10, 11]

    _cont, before_rows, has_more = log.snapshot_before(11, 2)
    assert [e.id for e in before_rows] == [9, 10]
    assert has_more is True

    _cont, evicted = log.snapshot_event(3)
    assert evicted is None
    _cont, retained = log.snapshot_event(10)
    assert retained is not None and retained.id == 10


def test_translate_sdk_event_bounds_oversized_represented_payloads() -> None:
    huge_arg = "x" * (MAX_RAW_INPUT_STR_CHARS + 500)
    start_events = translate_sdk_event(
        "tool.execution_start",
        {
            "toolCallId": "tc-1",
            "toolName": "create",
            "arguments": {"path": "a.py", "file_text": huge_arg},
        },
    )
    assert len(start_events) == 1
    raw_input = start_events[0][1]["raw_input"]
    assert raw_input["path"] == "a.py"
    assert len(raw_input["file_text"]) == MAX_RAW_INPUT_STR_CHARS
    assert raw_input["file_text"].endswith("\u2026")

    huge_output = "y" * (MAX_REPRESENTED_TEXT_CHARS + 500)
    done_events = translate_sdk_event(
        "tool.execution_complete",
        {
            "toolCallId": "tc-1",
            "success": True,
            "result": {"detailedContent": huge_output},
        },
    )
    assert len(done_events) == 1
    assert len(done_events[0][1]["content"][0]) == MAX_REPRESENTED_TEXT_CHARS
    assert done_events[0][1]["content"][0].endswith("\u2026")


def test_prune_orphans_reclaims_purged_sessions_from_store_and_backfill(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bridge.db")
    try:
        db.register_live_session(
            "alive-1",
            machine="host-a",
            cwd="/tmp/a",
            worktree_id="wt-a",
            repo="demo/repo",
            branch="main",
            role="interactive",
            pid=1111,
            now=1000.0,
        )
        db.register_live_session(
            "dead-1",
            machine="host-a",
            cwd="/tmp/b",
            worktree_id="wt-b",
            repo="demo/repo",
            branch="main",
            role="interactive",
            pid=2222,
            now=100.0,
        )
        db.reap_stale_live_sessions(
            now=2000.0,
            stale_seconds=60.0,
            purge_seconds=60.0,
            pid_alive=lambda pid: pid == 1111,
        )
        db.reap_stale_live_sessions(
            now=2200.0,
            stale_seconds=60.0,
            purge_seconds=60.0,
            pid_alive=lambda pid: pid == 1111,
        )
        retained = db.active_live_session_and_alias_ids()
        assert "alive-1" in retained
        assert "dead-1" not in retained

        store = LiveEventStore()
        store.ingest("alive-1", [{"type": "user.message", "id": "a1", "data": {"content": "hi"}}])
        store.ingest("dead-1", [{"type": "user.message", "id": "d1", "data": {"content": "bye"}}])
        bf = HistoryBackfill(started_at=500.0)
        bf._done.update({"alive-1", "dead-1"})

        assert store.prune_orphans(retained) == 1
        assert store.get("alive-1") is not None
        assert store.get("dead-1") is None
        assert bf.prune_orphans(retained) == 1
        assert "dead-1" not in bf._done and "alive-1" in bf._done
    finally:
        db.close()
