"""Focused regression tests for analytics schema v3 behavioral edge cases."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_logger.analytics import analyze_session
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_report import build_report, render_markdown_report


def _write_session(state_root: Path, sid: str, events: list[dict[str, Any]]) -> Path:
    sdir = state_root / sid
    sdir.mkdir(parents=True, exist_ok=True)
    with (sdir / "events.jsonl").open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    return sdir


def test_v3_envelope_child_model_rearm_nonzero_async_exit_and_denial_dedup(
    tmp_path: Path,
) -> None:
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "timestamp": "2026-12-20T10:00:00Z",
            "data": {"sessionId": "sess-r3", "selectedModel": "root-a"},
        },
        # Operator model_picker and startup sources must be preserved (not collapsed to "other")
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:01Z",
            "data": {"modelId": "root-b", "source": "model_picker"},
        },
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:02Z",
            "data": {"model": "root-b", "source": "startup"},
        },
        # Envelope-level agentId and source="agent" child model_change must be ignored
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:03Z",
            "agentId": "sub-agent-99",
            "data": {"previousModel": "root-b", "newModel": "child-m1", "source": "user"},
        },
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:04Z",
            "data": {"previousModel": "root-b", "newModel": "child-m2", "source": "agent"},
        },
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:04Z",
            "parentToolCallId": "ptc-9",
            "data": {"newModel": "child-m3", "subagentId": "sa-9", "source": "user"},
        },
        # Schedule create -> cancel -> rearm must remain active (1 uncancelled)
        {
            "type": "session.schedule_created",
            "timestamp": "2026-12-20T10:00:05Z",
            "data": {"scheduleId": "sched-9"},
        },
        {
            "type": "session.schedule_cancelled",
            "timestamp": "2026-12-20T10:00:06Z",
            "data": {"scheduleId": "sched-9"},
        },
        {
            "type": "session.schedule_rearmed",
            "timestamp": "2026-12-20T10:00:07Z",
            "data": {"scheduleId": "sched-9"},
        },
        # Async shell launched, then completes with success=False and exitCode=1 -> retired
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:10Z",
            "data": {
                "toolCallId": "tc-bg",
                "toolName": "bash",
                "arguments": {"mode": "async", "shellId": "bg-fail"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:11Z",
            "data": {
                "toolCallId": "tc-bg",
                "success": True,
                "shellExecution": {"shellId": "bg-fail"},
            },
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:12Z",
            "data": {"toolCallId": "tc-read-bg", "toolName": "read_bash", "arguments": {}},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:13Z",
            "data": {
                "toolCallId": "tc-read-bg",
                "success": False,
                "shellExecution": {"shellId": "bg-fail", "exitCode": 1},
            },
        },
        # Single operator rejection reported by both human_response and tool completion -> count 1
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:20Z",
            "data": {"toolCallId": "tc-deny-1", "toolName": "bash", "arguments": {}},
        },
        {
            "type": "human_response.recorded",
            "timestamp": "2026-12-20T10:00:21Z",
            "data": {
                "toolCallId": "tc-deny-1",
                "response": {"responseKind": "permission", "action": "denied"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:22Z",
            "data": {
                "toolCallId": "tc-deny-1",
                "success": False,
                "error": {"message": "Action denied by user"},
            },
        },
    ]

    doc = analyze_session(_write_session(tmp_path / "session-state", "sess-r3", events))
    beh = doc["behavior"]
    assert doc["selected_model"] == "root-b"
    assert beh["model_switches"]["switch_count"] == 1
    assert beh["model_switches"]["by_source"] == {"model_picker": 1, "startup": 1}
    assert beh["dangling_obligations"]["uncancelled_schedule_count"] == 1
    assert beh["dangling_obligations"]["unstopped_async_shells"] == 0
    assert beh["human_interruptions"]["human_response_count"] == 1
    assert beh["human_interruptions"]["operator_denial_count"] == 1


def test_v3_report_root_only_switch_rate_and_unclosed_tools_turns_aggregation(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    # Session 1: root uses model-b and switches away to model-c
    _write_session(
        corpus / "host-a" / "session-state",
        "sess-root-b",
        [
            {
                "type": "session.start",
                "timestamp": "2026-12-20T10:00:00Z",
                "data": {"sessionId": "sess-root-b", "selectedModel": "model-b"},
            },
            {
                "id": "u-rb",
                "type": "session.usage_record",
                "timestamp": "2026-12-20T10:00:01Z",
                "data": {
                    "usage": {
                        "accounting": {"usageId": "u-rb"},
                        "model": "model-b",
                        "inputTokens": 1000,
                        "outputTokens": 100,
                    }
                },
            },
            {
                "type": "session.model_change",
                "timestamp": "2026-12-20T10:00:02Z",
                "data": {"previousModel": "model-b", "newModel": "model-c", "source": "user"},
            },
        ],
    )
    # Session 2: root uses model-a; ONLY a subagent uses model-b; ends mid-turn with open tool
    _write_session(
        corpus / "host-a" / "session-state",
        "sess-sub-b-midturn",
        [
            {
                "type": "session.start",
                "timestamp": "2026-12-20T11:00:00Z",
                "data": {"sessionId": "sess-sub-b-midturn", "selectedModel": "model-a"},
            },
            {
                "type": "assistant.turn_start",
                "timestamp": "2026-12-20T11:00:01Z",
                "data": {"turnId": "1"},
            },
            {
                "id": "u-ra",
                "type": "session.usage_record",
                "timestamp": "2026-12-20T11:00:02Z",
                "data": {
                    "usage": {
                        "accounting": {"usageId": "u-ra"},
                        "model": "model-a",
                        "inputTokens": 1000,
                        "outputTokens": 100,
                    }
                },
            },
            {
                "id": "u-sb",
                "type": "session.usage_record",
                "timestamp": "2026-12-20T11:00:03Z",
                "data": {
                    "usage": {
                        "accounting": {"usageId": "u-sb"},
                        "model": "model-b",
                        "parentToolCallId": "sub-1",
                        "inputTokens": 500,
                        "outputTokens": 50,
                    }
                },
            },
            {
                "type": "tool.execution_start",
                "timestamp": "2026-12-20T11:00:04Z",
                "data": {"toolCallId": "tc-dangling", "toolName": "bash", "arguments": {}},
            },
        ],
    )

    out_dir = tmp_path / "analytics"
    compile_daily_analytics(out_dir=out_dir, corpus_root=corpus)
    report = build_report(out_dir)
    beh = report["behavior"]

    # Root-only presence for model-b is 1 (not 2), so switch-away rate is 1.0
    assert beh["model_switches"]["switch_away_rate_by_model"] == {"model-b": 1.0}
    do = beh["dangling_obligations"]
    assert do["unclosed_tool_calls"] == 1
    assert do["unclosed_turns"] == 1
    assert do["ended_mid_turn_sessions"] == 1

    md = render_markdown_report(report)
    assert "1 unclosed tools" in md
    assert "1 unclosed turns (1 ended mid-turn)" in md


def test_v3_nonfinite_exit_code_and_truncated_assistant_message_mid_turn(
    tmp_path: Path,
) -> None:
    from agent_logger.analytics_behavior import _signed_int

    assert _signed_int(float("inf")) is None
    assert _signed_int(float("-inf")) is None
    assert _signed_int(float("nan")) is None

    # Truncated journal: assistant.turn_start -> assistant.message with no turn_end
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "timestamp": "2026-12-20T12:00:00Z",
            "data": {"sessionId": "sess-trunc", "selectedModel": "model-a"},
        },
        {
            "type": "assistant.turn_start",
            "timestamp": "2026-12-20T12:00:01Z",
            "data": {"turnId": "1"},
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-12-20T12:00:02Z",
            "data": {"content": "Working on it..."},
        },
    ]
    doc = analyze_session(_write_session(tmp_path / "session-state", "sess-trunc", events))
    assert doc["health"]["unclosed_turns"] == 1
    assert doc["health"]["ended_mid_turn"] is True
    assert doc["behavior"]["dangling_obligations"]["ended_mid_turn"] is True
