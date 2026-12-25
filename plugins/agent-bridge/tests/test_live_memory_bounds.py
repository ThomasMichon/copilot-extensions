"""Regression tests for represented live-session memory bounds and orphan pruning."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.live_backfill import HistoryBackfill
from agent_bridge.live_memory_bounds import (
    MAX_RAW_INPUT_KEY_CHARS,
    MAX_RAW_INPUT_STR_CHARS,
    MAX_REPRESENTED_EVENTS,
    MAX_REPRESENTED_TEXT_CHARS,
    prune_orphaned_live_state,
)
from agent_bridge.live_representation import LiveEventStore, translate_sdk_event
from agent_bridge.live_runtime import capture_live_events, restore_live_events
from agent_bridge.result_snapshot import build_represented_result_snapshot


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


def test_event_log_tool_statistics_stay_consistent_across_eviction() -> None:
    log = EventLog(session_id="bounded-stats", telemetry_source="represented", max_events=4)
    # Events: 1=tool_call_start, 2=msg, 3=tool_call_start, 4=msg, 5=tool_call_start, 6=msg
    kinds = [
        "tool_call_start",
        "agent_message",
        "tool_call_start",
        "agent_message",
        "tool_call_start",
        "agent_message",
    ]
    for idx, kind in enumerate(kinds, start=1):
        data = {"tool_call_id": f"tc-{idx}", "name": "shell"} if kind == "tool_call_start" else {"text": f"m-{idx}"}
        log.append(kind, data)

    _cont, floor, head, _rows, stats = log.snapshot_observation_with_statistics()
    assert (floor, head) == (3, 6)
    assert stats.unavailable_reason is None
    assert stats.observed_records == 4
    assert stats.floor == 3
    assert stats.head == 6
    assert stats.contiguous is True
    # Retained window [3..6] contains tool_call_start at 3 and 5 (event 1 was evicted).
    assert stats.start_occurrences == 2


def test_prune_orphaned_live_state_preserves_concurrent_registration_and_revival() -> None:
    store = LiveEventStore()
    store.ingest("dead-1", [{"type": "user.message", "id": "d1", "data": {"content": "old"}}])
    store.ingest("revived-1", [{"type": "user.message", "id": "r1", "data": {"content": "stale"}}])
    bf = HistoryBackfill(started_at=500.0)
    bf._done.update({"dead-1", "revived-1"})

    class _ConcurrentDB:
        def active_live_session_and_alias_ids(self) -> set[str]:
            # Simulate a brand-new session registering and ingesting AND an
            # existing session reviving after the SELECT snapshot is taken.
            store.ingest("new-1", [{"type": "user.message", "id": "n1", "data": {"content": "fresh"}}])
            store.ingest("revived-1", [{"type": "user.message", "id": "r2", "data": {"content": "alive"}}])
            bf._pending["new-1"] = {"deadline": 9999.0, "held": []}
            bf._bump("new-1")
            bf._bump("revived-1")
            return set()

    app_state = SimpleNamespace(live_event_store=store, history_backfill=bf)
    pruned = asyncio.run(prune_orphaned_live_state(_ConcurrentDB(), app_state))
    assert pruned == 1
    assert store.get("dead-1") is None
    new_log = store.get("new-1")
    revived_log = store.get("revived-1")
    assert new_log is not None and new_log.latest_id == 1
    assert revived_log is not None and revived_log.latest_id == 2
    assert "dead-1" not in bf._done
    assert "new-1" in bf._pending
    assert "revived-1" in bf._done


def test_restored_represented_logs_keep_max_events_cap() -> None:
    store = LiveEventStore()
    store.ingest("live", [{"type": "user.message", "id": "u0", "data": {"content": "seed"}}])
    restored = restore_live_events(capture_live_events(store))
    target = restored.get("live")
    assert target is not None
    assert target._max_events == MAX_REPRESENTED_EVENTS
    for i in range(MAX_REPRESENTED_EVENTS + 10):
        target.append("agent_message", {"text": f"msg-{i}"})
    assert len(target.get_events()) == MAX_REPRESENTED_EVENTS
    assert target.latest_id == MAX_REPRESENTED_EVENTS + 11
    stats = target.snapshot_observation_with_statistics()[-1]
    assert stats.unavailable_reason is None
    assert stats.observed_records == MAX_REPRESENTED_EVENTS


def test_translate_sdk_event_bounds_oversized_dict_keys_without_collision() -> None:
    prefix = "k" * (MAX_RAW_INPUT_KEY_CHARS + 200)
    k1 = prefix + "-one"
    k2 = prefix + "-two"
    # Pre-construct the exact truncated name k1 would take at idx=0 to verify
    # a subsequent in-limit key cannot overwrite an earlier oversized key.
    k1_truncated = k1[: MAX_RAW_INPUT_KEY_CHARS - len("~0\u2026")] + "~0\u2026"
    nested_k = "n" * (MAX_RAW_INPUT_KEY_CHARS + 300)
    events = translate_sdk_event(
        "tool.execution_start",
        {
            "toolCallId": "tc-keys",
            "toolName": "custom",
            "arguments": {k1: 1, k1_truncated: 2, k2: {nested_k: "v"}},
        },
    )
    assert len(events) == 1
    raw_input = events[0][1]["raw_input"]
    assert len(raw_input) == 3
    assert raw_input[k1_truncated] == 2
    assert 1 in raw_input.values()
    assert all(len(key) <= MAX_RAW_INPUT_KEY_CHARS for key in raw_input)
    nested = [val for val in raw_input.values() if isinstance(val, dict)]
    assert len(nested) == 1
    assert all(len(key) <= MAX_RAW_INPUT_KEY_CHARS for key in nested[0])


def test_represented_result_snapshot_reports_discontinuous_after_head_eviction(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bridge.db")
    try:
        db.register_live_session(
            "evict-1",
            machine="host-a",
            cwd="/tmp/a",
            worktree_id="wt-a",
            repo="demo/repo",
            branch="main",
            role="interactive",
            pid=1111,
            now=1000.0,
        )
        reg = db.get_live_session("evict-1")
        assert reg is not None
        log = EventLog(session_id="evict-1", telemetry_source="represented", max_events=4)
        log.append("agent_message", {"text": "m1"})
        first = build_represented_result_snapshot(
            registration=reg,
            event_log=log,
            requested_ref="evict-1",
            position=None,
        )
        pos_at_1 = first.incremental.position
        assert pos_at_1 is not None

        # Append 5 more events (IDs 2..6) -> retained window is [3..6]; ID 2 evicted.
        for i in range(2, 7):
            log.append("agent_message", {"text": f"m{i}"})

        # Reading from pre-eviction position 1 (after=1 < floor-1=2) must be discontinuous.
        after_evict = build_represented_result_snapshot(
            registration=reg,
            event_log=log,
            requested_ref="evict-1",
            position=pos_at_1,
        )
        assert after_evict.incremental.availability == "discontinuous"
        assert "evicted" in (after_evict.incremental.reason or "")

        # Reading fresh tail without position marks truncated_before=True since floor > 1.
        tail = build_represented_result_snapshot(
            registration=reg,
            event_log=log,
            requested_ref="evict-1",
            position=None,
        )
        assert tail.incremental.availability == "available"
        assert tail.incremental.truncated_before is True
    finally:
        db.close()
