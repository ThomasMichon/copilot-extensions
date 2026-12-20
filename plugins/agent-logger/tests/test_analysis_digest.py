"""Tests for ``--profile analysis`` collation, rendering, and ``00-analytics.json``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import agent_logger.segmenter.collate as collate
import agent_logger.segmenter.digest as digest
import agent_logger.segmenter.turn_stream as turn_stream


def _ts(hms: str) -> str:
    return f"2026-02-01T{hms}Z"


def _write_session(session_dir: Path, events: list[dict[str, Any]]) -> Path:
    session_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(e) for e in events]
    (session_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (session_dir / "workspace.yaml").write_text(
        "id: sid-analysis\ncwd: /repo\nbranch: feat/analysis\nsummary: Test session\n",
        encoding="utf-8",
    )
    return session_dir


def _rich_events() -> list[dict[str, Any]]:
    """Build a synthetic session exercising usage, retries, subagents, and markers."""
    return [
        {
            "type": "session.start",
            "timestamp": _ts("00:00:00"),
            "data": {
                "sessionId": "sid-analysis",
                "copilotVersion": "1.5.0",
                "startTime": _ts("00:00:00"),
                "context": {
                    "cwd": "/repo",
                    "gitRoot": "/repo",
                    "branch": "feat/analysis",
                    "headCommit": "abcdef0123456789",
                },
            },
        },
        # Pre-turn startup instruction update (turn 0)
        {
            "type": "instruction.update",
            "timestamp": _ts("00:00:01"),
            "data": {
                "name": "repo-policy",
                "authority": "repository",
                "boundary": "workspace",
                "lifetime": "session",
                "content": "SECRET_BODY_SHOULD_NOT_BE_DUMPED " * 20,
            },
        },
        # Turn 1: skill + usage + tool timing + 2 consecutive failures + subagent
        {
            "type": "user.message",
            "timestamp": _ts("00:01:00"),
            "data": {"content": "Investigate and fix the build"},
        },
        {
            "type": "skill.invoked",
            "timestamp": _ts("00:01:01"),
            "data": {
                "name": "working-cross-repo",
                "pluginName": "agent-worktrees",
                "source": "plugin",
                "trigger": "tool",
                "model": "model-alpha",
            },
        },
        {
            "type": "assistant.message",
            "timestamp": _ts("00:01:02"),
            "data": {
                "content": "Checking the build now.",
                "toolRequests": [
                    {"name": "report_intent", "toolCallId": "ri-1", "arguments": {"intent": "test"}},
                    {"name": "powershell", "toolCallId": "tc-1", "arguments": {"command": "pytest", "description": "Run tests"}},
                    {"name": "report_intent", "toolCallId": "ri-2", "arguments": {"intent": "retry"}},
                    {"name": "powershell", "toolCallId": "tc-2", "arguments": {"command": "pytest -k foo", "description": "Retry tests"}},
                    {"name": "task", "toolCallId": "sub-1", "arguments": {"agent_type": "explore", "description": "Scan module"}},
                ],
            },
        },
        {
            "type": "session.usage_record",
            "timestamp": _ts("00:01:02.500"),
            "data": {
                "usage": {
                    "apiCallId": "api-1",
                    "model": "model-alpha",
                    "inputTokens": 10000,
                    "outputTokens": 500,
                    "cacheReadTokens": 8000,
                    "cacheWriteTokens": 500,
                    "reasoningTokens": 120,
                    "duration": 2400,
                    "copilotUsage": {"totalNanoAiu": 1500000000},
                }
            },
        },
        # Duplicate legacy assistant.usage for the same apiCallId -> must dedup
        {
            "type": "assistant.usage",
            "timestamp": _ts("00:01:02.600"),
            "data": {
                "apiCallId": "api-1",
                "model": "model-alpha",
                "inputTokens": 10000,
                "outputTokens": 500,
                "duration": 2400,
                "totalNanoAiu": 1500000000,
            },
        },
        # Skipped tool completes between failures — must NOT break the retry streak
        {"type": "tool.execution_start", "timestamp": _ts("00:01:03.000"), "data": {"toolCallId": "tc-1", "toolName": "powershell"}},
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:03.450"),
            "data": {
                "toolCallId": "tc-1",
                "success": False,
                "result": {"content": "AssertionError: boom"},
                "error": {"message": "exit code 1"},
            },
        },
        {"type": "tool.execution_start", "timestamp": _ts("00:01:03.500"), "data": {"toolCallId": "ri-2", "toolName": "report_intent"}},
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:03.510"), "data": {"toolCallId": "ri-2", "success": True, "result": {"content": "ok"}}},
        {"type": "tool.execution_start", "timestamp": _ts("00:01:04.000"), "data": {"toolCallId": "tc-2", "toolName": "powershell"}},
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:04.800"),
            "data": {
                "toolCallId": "tc-2",
                "success": False,
                "result": {"content": "AssertionError: still failing"},
            },
        },
        # Subagent started in Turn 1 (parent) + nested child subagent
        {
            "type": "subagent.started",
            "timestamp": _ts("00:01:05.000"),
            "data": {
                "toolCallId": "sub-1",
                "agentName": "explore",
                "agentDisplayName": "Explore Agent",
                "agentType": "explore",
                "model": "model-fast",
                "executionMode": "sync",
            },
        },
        {
            "type": "subagent.completed",
            "timestamp": _ts("00:01:09.200"),
            "data": {
                "toolCallId": "sub-1",
                "agentName": "explore",
                "agentDisplayName": "Explore Agent",
                "model": "model-fast",
                "durationMs": 4200,
                "totalTokens": 6400,
                "totalToolCalls": 3,
                "cancelled": False,
            },
        },
        {"type": "tool.execution_start", "timestamp": _ts("00:01:05.000"), "data": {"toolCallId": "sub-1", "toolName": "task"}},
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:09.250"), "data": {"toolCallId": "sub-1", "success": True, "result": {"content": "found root cause"}}},
        # Turn 2: third failure on powershell (new streak after task succeeded) -> wait, let's test recovery + compaction + context_cleared
        {
            "type": "user.message",
            "timestamp": _ts("00:02:00"),
            "data": {"content": "Apply fix and re-run"},
        },
        {
            "type": "assistant.message",
            "timestamp": _ts("00:02:01"),
            "data": {
                "content": "Retrying edit and tests.",
                "toolRequests": [
                    {"name": "edit", "toolCallId": "tc-3", "arguments": {"path": "/repo/a.py", "old_str": "x = 1"}},
                    {"name": "edit", "toolCallId": "tc-4", "arguments": {"path": "/repo/a.py", "old_str": "x = 2"}},
                    {"name": "edit", "toolCallId": "tc-5", "arguments": {"path": "/repo/a.py", "old_str": "x = 3"}},
                ],
            },
        },
        {
            "type": "assistant.usage",
            "timestamp": _ts("00:02:01.500"),
            "data": {
                "apiCallId": "api-2",
                "model": "model-beta",
                "inputTokens": 12000,
                "outputTokens": 700,
                "cacheReadTokens": 9000,
                "duration": 3100,
                "copilotUsage": {"totalNanoAiu": 2000000000},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:02:02.000"),
            "data": {
                "toolCallId": "tc-3",
                "success": False,
                "durationMs": 55,
                "result": {"content": "no match"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:02:02.200"),
            "data": {
                "toolCallId": "tc-4",
                "success": False,
                "toolTelemetry": {"metrics": {"duration_seconds": 0.12}},
                "result": {"content": "no match again"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:02:02.400"),
            "data": {
                "toolCallId": "tc-5",
                "success": True,
                "durationMs": 80,
                "result": {"content": "updated /repo/a.py"},
            },
        },
        {
            "type": "session.compaction_start",
            "timestamp": _ts("00:02:10"),
            "data": {
                "compactionAttemptId": "cmp-1",
                "trigger": "auto",
                "model": "model-beta",
                "currentTokens": 160000,
                "tokenLimit": 200000,
            },
        },
        {
            "type": "session.compaction_complete",
            "timestamp": _ts("00:02:15"),
            "data": {
                "compactionAttemptId": "cmp-1",
                "success": True,
                "outcome": "applied",
                "trigger": "auto",
                "preCompactionTokens": 160000,
                "postCompactionTokens": 45000,
                "tokensRemoved": 115000,
                "messagesRemoved": 32,
                "tokenLimit": 200000,
                "checkpointNumber": 1,
                "attemptMetrics": {"durationMs": 5000},
            },
        },
        {
            "type": "session.context_cleared",
            "timestamp": _ts("00:02:20"),
            "data": {
                "messagesCleared": 40,
                "initialMessage": "Continue from checkpoint",
            },
        },
    ]


def _read_dir(path: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(path.iterdir())}


def test_default_log_profile_is_byte_identical_even_with_analysis_events(tmp_path: Path) -> None:
    session_dir = _write_session(tmp_path / "sess", _rich_events())

    # Turn dicts under log profile must keep exact legacy keys only.
    log_parsed = collate.parse_events(session_dir, None, 200)
    explicit_log = collate.parse_events(session_dir, None, 200, profile="log")
    assert log_parsed == explicit_log
    assert len(log_parsed["turns"]) == 2
    for turn in log_parsed["turns"]:
        assert set(turn.keys()) == {"user_message", "timestamp", "assistant_messages", "tool_calls"}
        for tc in turn["tool_calls"]:
            assert set(tc.keys()) == {"id", "tool", "args", "result", "success"}

    # Segmented digests must be 100% byte-identical and emit no 00-analytics.json.
    out_default = tmp_path / "out_default"
    out_explicit = tmp_path / "out_explicit"
    res_default = digest.build_session_digest(session_dir, out_default, segment_size=500, max_tool_output=200)
    res_explicit = digest.build_session_digest(
        session_dir, out_explicit, segment_size=500, max_tool_output=200, profile="log",
    )
    assert res_default.files == res_explicit.files
    assert digest.DIGEST_ANALYTICS_FILE not in res_default.files
    assert _read_dir(out_default) == _read_dir(out_explicit)
    assert res_default.analytics is None

    # Single-file render must be byte-identical.
    s_default = digest.render_session_digest(session_dir, max_tool_output=200)
    s_explicit = digest.render_session_digest(session_dir, max_tool_output=200, profile="log")
    assert s_default == s_explicit


def test_clear_digest_dir_removes_stale_analytics_sidecar_on_log_rerun(tmp_path: Path) -> None:
    session_dir = _write_session(tmp_path / "sess", _rich_events())
    out = tmp_path / "out"

    digest.build_session_digest(session_dir, out, profile="analysis")
    assert (out / digest.DIGEST_ANALYTICS_FILE).exists()

    digest.build_session_digest(session_dir, out, profile="log", clean=True)
    assert not (out / digest.DIGEST_ANALYTICS_FILE).exists()


def test_invalid_profile_raises_value_error(tmp_path: Path) -> None:
    session_dir = _write_session(tmp_path / "sess", _rich_events())
    with pytest.raises(ValueError, match="Unknown digest profile"):
        turn_stream.TurnStream(session_dir, None, 200, profile="bogus")
    with pytest.raises(ValueError, match="Unknown digest profile"):
        digest.build_session_digest(session_dir, tmp_path / "out", profile="bogus")
    with pytest.raises(ValueError, match="Unknown digest profile"):
        digest.render_session_digest(session_dir, profile="bogus")


def test_analysis_profile_turn_stream_and_sidecar_complete_coverage(tmp_path: Path) -> None:
    session_dir = _write_session(tmp_path / "sess", _rich_events())
    out = tmp_path / "out"

    res = digest.build_session_digest(
        session_dir, out, segment_size=10_000, max_tool_output=200, profile="analysis",
    )

    assert res.profile == "analysis"
    assert res.files[:2] == [digest.DIGEST_CONTEXT_FILE, digest.DIGEST_ANALYTICS_FILE]
    assert res.analytics is not None

    sidecar_path = out / digest.DIGEST_ANALYTICS_FILE
    assert sidecar_path.exists()
    analytics = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert analytics == res.analytics

    assert analytics["schema"] == digest.ANALYTICS_SCHEMA
    assert analytics["schema_version"] == 1
    assert analytics["profile"] == "analysis"
    assert analytics["session_id"] == "sid-analysis"

    # Q1: usage, models, tokens, api_ms, nano_aiu (deduped api-1 + api-2)
    summary = analytics["summary"]
    assert summary["turns"] == 2
    assert summary["api_calls"] == 2
    assert summary["models"] == ["model-alpha", "model-beta"]
    assert summary["input_tokens"] == 22000
    assert summary["output_tokens"] == 1200
    assert summary["cache_read_tokens"] == 17000
    assert summary["cache_write_tokens"] == 500
    assert summary["reasoning_tokens"] == 120
    assert summary["api_ms"] == 5500
    assert summary["nano_aiu"] == 3500000000
    assert summary["cache_hit_ratio"] == round(17000 / 22000, 4)
    assert summary["wall_ms"] == 140_000  # 00:00:00 -> 00:02:20

    assert analytics["models"]["model-alpha"]["api_ms"] == 2400
    assert analytics["models"]["model-alpha"]["nano_aiu"] == 1500000000
    assert analytics["models"]["model-beta"]["api_ms"] == 3100
    assert analytics["models"]["model-beta"]["nano_aiu"] == 2000000000

    # Q2: tool duration, failures, retry streaks
    assert summary["tool_calls"] == 6
    assert summary["failed_tool_calls"] == 4
    assert summary["retry_streak_count"] == 2
    assert summary["max_retry_streak"] == 2
    assert analytics["tools"]["powershell"] == {
        "calls": 2,
        "failures": 2,
        "measured_duration_calls": 2,
        "total_duration_ms": 1250,  # 450 + 800
        "max_duration_ms": 800,
    }
    assert analytics["tools"]["edit"] == {
        "calls": 3,
        "failures": 2,
        "measured_duration_calls": 3,
        "total_duration_ms": 255,  # 55 + 120 + 80
        "max_duration_ms": 120,
    }
    streaks = analytics["retry_streaks"]
    assert len(streaks) == 2
    # Streak 1: powershell failed twice (intervening report_intent ignored), then task succeeded -> recovered=False
    assert streaks[0] == {
        "tool": "powershell",
        "length": 2,
        "start_turn": 1,
        "end_turn": 1,
        "recovered": False,
        "tool_call_ids": ["tc-1", "tc-2"],
    }
    # Streak 2: edit failed twice, then edit succeeded -> recovered=True
    assert streaks[1] == {
        "tool": "edit",
        "length": 2,
        "start_turn": 2,
        "end_turn": 2,
        "recovered": True,
        "tool_call_ids": ["tc-3", "tc-4"],
    }
    assert [ft["id"] for ft in analytics["failed_tools"]] == ["tc-1", "tc-2", "tc-3", "tc-4"]
    assert analytics["failed_tools"][0]["error"] == "exit code 1"
    assert analytics["failed_tools"][1]["retry_streak"] == 2
    assert analytics["failed_tools"][3]["retry_streak"] == 2

    # Q3: subagent lineage
    assert summary["subagent_count"] == 1
    assert analytics["subagents"] == [
        {
            "tool_call_id": "sub-1",
            "parent_tool_call_id": None,
            "agent_name": "explore",
            "agent_display_name": "Explore Agent",
            "agent_type": "explore",
            "model": "model-fast",
            "execution_mode": "sync",
            "started_turn": 1,
            "completed_turn": 1,
            "started_at": _ts("00:01:05.000"),
            "completed_at": _ts("00:01:09.200"),
            "status": "completed",
            "duration_ms": 4200,
            "total_tokens": 6400,
            "total_tool_calls": 3,
            "error": None,
        }
    ]

    # Q4: skills & instruction updates (including pre-turn turn=0 without dumping body)
    assert summary["skill_invocations"] == 1
    assert analytics["skills"][0]["name"] == "working-cross-repo"
    assert analytics["skills"][0]["plugin_name"] == "agent-worktrees"
    assert analytics["skills"][0]["turn"] == 1

    assert summary["instruction_updates"] == 1
    iu = analytics["instruction_updates"][0]
    assert iu["turn"] == 0
    assert iu["name"] == "repo-policy"
    assert iu["authority"] == "repository"
    assert iu["content_chars"] == len("SECRET_BODY_SHOULD_NOT_BE_DUMPED " * 20)
    assert "SECRET_BODY_SHOULD_NOT_BE_DUMPED" not in sidecar_path.read_text(encoding="utf-8")

    # Q5: compactions & context clears
    assert summary["compactions"] == 1
    assert summary["context_clears"] == 1
    assert len(analytics["compactions"]) == 2  # start + complete
    complete_cmp = [c for c in analytics["compactions"] if c["event"] == "complete"][0]
    assert complete_cmp["pre_tokens"] == 160000
    assert complete_cmp["post_tokens"] == 45000
    assert complete_cmp["tokens_removed"] == 115000
    assert complete_cmp["messages_removed"] == 32
    assert complete_cmp["duration_ms"] == 5000
    assert analytics["context_clears"] == [
        {
            "turn": 2,
            "timestamp": _ts("00:02:20"),
            "messages_cleared": 40,
            "has_initial_message": True,
        }
    ]

    # Verify rendered Markdown markers & context file
    ctx_md = (out / digest.DIGEST_CONTEXT_FILE).read_text(encoding="utf-8")
    assert "- **Profile:** analysis" in ctx_md
    assert "00-analytics.json" in ctx_md
    assert "- **Retry streaks:** 2 (max=2)" in ctx_md
    assert "- **Total nano AIU:** 3,500,000,000" in ctx_md

    turns_md = (out / "01-turns.md").read_text(encoding="utf-8")
    assert "*Usage: model=`model-alpha`" in turns_md
    assert "api_ms=2400" in turns_md
    assert "nano_aiu=1500000000" in turns_md
    assert "[✗ FAILED 450ms]" in turns_md
    assert "[✗ FAILED 800ms] [RETRY-STREAK x2]" in turns_md
    assert "[RECOVERED after 2 failures]" in turns_md
    assert "`[subagent.started]` `explore`" in turns_md
    assert "`[subagent.completed]` `explore`" in turns_md
    assert "`[skill.invoked]` `working-cross-repo`" in turns_md
    assert "`[compaction.complete]`" in turns_md
    assert "`[context_cleared]`" in turns_md
    assert "SECRET_BODY_SHOULD_NOT_BE_DUMPED" not in turns_md


def test_unknown_usage_and_duration_remain_none_not_zero(tmp_path: Path) -> None:
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "hello"}},
        {
            "type": "assistant.message",
            "timestamp": _ts("00:01:01"),
            "data": {
                "content": "hi",
                "toolRequests": [{"name": "view", "toolCallId": "v1", "arguments": {"path": "/a"}}],
            },
        },
        {
            "type": "assistant.usage",
            "timestamp": _ts("00:01:01"),
            "data": {
                "model": "legacy-model",
                "inputTokens": 100,
                "outputTokens": 20,
                # bool values must be rejected, missing nanoAiu/duration must stay None
                "cacheReadTokens": True,
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:02"),
            "data": {"toolCallId": "v1", "success": True, "result": {"content": "ok"}},
        },
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    res = digest.build_session_digest(session_dir, tmp_path / "out", profile="analysis")
    assert res.analytics is not None
    summary = res.analytics["summary"]
    assert summary["api_ms"] is None
    assert summary["nano_aiu"] is None
    assert summary["tool_duration_ms"] is None
    assert summary["cache_read_tokens"] is None
    assert summary["measured_calls"]["cache_read_tokens"] == 0
    assert summary["measured_calls"]["input_tokens"] == 1
    assert res.analytics["tools"]["view"]["total_duration_ms"] is None

    # Negative token and meter quantities must be rejected as unknown, never subtracted.
    neg_events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "neg"}},
        {
            "type": "session.usage_record", "timestamp": _ts("00:01:01"),
            "data": {"usage": {"apiCallId": "neg-1", "model": "m1", "inputTokens": -1, "outputTokens": -5, "copilotUsage": {"totalNanoAiu": -100}}},
        },
    ]
    neg_res = digest.build_session_digest(_write_session(tmp_path / "neg", neg_events), tmp_path / "neg_out", profile="analysis")
    assert neg_res.analytics is not None
    ns = neg_res.analytics["summary"]
    assert ns["input_tokens"] is None and ns["output_tokens"] is None and ns["nano_aiu"] is None
    assert ns["measured_calls"]["input_tokens"] == 0 and ns["measured_calls"]["nano_aiu"] == 0


def test_cross_turn_retry_streak_and_failed_or_cancelled_subagents(tmp_path: Path) -> None:
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "t1"}},
        {
            "type": "assistant.message",
            "timestamp": _ts("00:01:01"),
            "data": {
                "toolRequests": [
                    {"name": "powershell", "toolCallId": "p1", "arguments": {"command": "cmd1"}},
                ],
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:02"),
            "data": {"toolCallId": "p1", "success": False, "result": "fail1"},
        },
        {
            "type": "subagent.started",
            "timestamp": _ts("00:01:03"),
            "data": {
                "toolCallId": "s-parent",
                "agentName": "general-purpose",
                "model": "m1",
            },
        },
        {
            "type": "subagent.started",
            "timestamp": _ts("00:01:04"),
            "data": {
                "toolCallId": "s-child",
                "parentToolCallId": "s-parent",
                "agentName": "explore",
                "model": "m2",
            },
        },
        {"type": "user.message", "timestamp": _ts("00:02:00"), "data": {"content": "t2"}},
        {
            "type": "assistant.message",
            "timestamp": _ts("00:02:01"),
            "data": {
                "toolRequests": [
                    {"name": "powershell", "toolCallId": "p2", "arguments": {"command": "cmd2"}},
                    {"name": "powershell", "toolCallId": "p3", "arguments": {"command": "cmd3"}},
                ],
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:02:02"),
            "data": {"toolCallId": "p2", "success": False, "result": "fail2"},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:02:03"),
            "data": {"toolCallId": "p3", "success": False, "result": "fail3"},
        },
        {
            "type": "subagent.failed",
            "timestamp": _ts("00:02:04"),
            "data": {
                "toolCallId": "s-child",
                "parentToolCallId": "s-parent",
                "agentName": "explore",
                "error": {"message": "timed out"},
            },
        },
        {
            "type": "subagent.completed",
            "timestamp": _ts("00:02:08"),
            "data": {
                "toolCallId": "s-parent",
                "agentName": "general-purpose",
                "cancelled": True,
            },
        },
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    res = digest.build_session_digest(session_dir, tmp_path / "out", profile="analysis")
    assert res.analytics is not None

    assert res.analytics["retry_streaks"] == [
        {
            "tool": "powershell",
            "length": 3,
            "start_turn": 1,
            "end_turn": 2,
            "recovered": False,
            "tool_call_ids": ["p1", "p2", "p3"],
        }
    ]

    by_id = {s["tool_call_id"]: s for s in res.analytics["subagents"]}
    assert by_id["s-child"]["parent_tool_call_id"] == "s-parent"
    assert by_id["s-child"]["status"] == "failed"
    assert by_id["s-child"]["error"] == "timed out"
    assert by_id["s-child"]["duration_ms"] == 60_000  # timestamp fallback 01:04 -> 02:04
    assert by_id["s-parent"]["status"] == "cancelled"
    assert by_id["s-parent"]["duration_ms"] == 65_000  # timestamp fallback 01:03 -> 02:08


def test_analysis_window_respects_since_and_cutoff(tmp_path: Path) -> None:
    session_dir = _write_session(tmp_path / "sess", _rich_events())
    res = digest.build_session_digest(
        session_dir,
        tmp_path / "out",
        since=_ts("00:01:30"),
        cutoff=_ts("00:02:16"),
        profile="analysis",
    )
    assert res.analytics is not None
    assert res.analytics["summary"]["turns"] == 1
    assert res.analytics["summary"]["models"] == ["model-beta"]
    assert res.analytics["summary"]["compactions"] == 1
    assert res.analytics["summary"]["context_clears"] == 0  # at 00:02:20 > cutoff
    assert res.analytics["summary"]["wall_ms"] == 15_000  # 00:02:00 -> 00:02:15 (excludes pre-since session.start)


def test_interrupted_analysis_write_segments_removes_analytics_and_context(tmp_path: Path) -> None:
    events = [
        *_rich_events(),
        {"type": "user.message", "timestamp": _ts("00:03:00"), "data": {"content": "turn 3"}},
        {"type": "assistant.message", "timestamp": _ts("00:03:01"), "data": {"content": "reply 3"}},
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    out = tmp_path / "out"
    out.mkdir()
    (out / digest.DIGEST_CONTEXT_FILE).write_text("stale", encoding="utf-8")
    (out / digest.DIGEST_ANALYTICS_FILE).write_text("{}", encoding="utf-8")

    def _boom() -> Iterator[dict[str, Any]]:
        for i, turn in enumerate(turn_stream.TurnStream(session_dir, None, 200, profile="analysis")):
            if i == 2:
                raise RuntimeError("boom")
            yield turn

    with pytest.raises(RuntimeError, match="boom"):
        digest.write_segments({}, {}, [], _boom(), [], None, out, 1, 200, profile="analysis")

    # Turn 1's segment was closed when turn 2 opened 02-turns.md; open 02-turns.md,
    # 00-analytics.json, and 00-context.md are removed on interruption.
    assert not (out / digest.DIGEST_CONTEXT_FILE).exists()
    assert not (out / digest.DIGEST_ANALYTICS_FILE).exists()
    assert sorted(p.name for p in out.iterdir()) == ["01-turns.md"]


def test_collate_cli_and_nas_analysis_profile_do_not_clobber_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    session_dir = _write_session(tmp_path / "sid-analysis", _rich_events())

    # CLI segmented mode (--output-dir)
    out = tmp_path / "cli-out"
    collate.main([str(session_dir), "--output-dir", str(out), "--profile", "analysis"])
    stdout = capsys.readouterr().out
    assert "00-analytics.json" in stdout
    assert (out / "00-analytics.json").exists()
    assert (out / "00-context.md").exists()

    # CLI single-file stdout mode
    collate.main([str(session_dir), "--profile", "analysis"])
    single_out = capsys.readouterr().out
    assert "- **Profile:** analysis" in single_out
    assert "[✗ FAILED 450ms]" in single_out
    assert "nano_aiu=1500000000" in single_out

    # NAS mode: log writes full/, analysis writes full--analysis/ without clobbering full/
    nas = tmp_path / "nas"
    _, log_dir = collate.write_to_nas(
        session_dir, "sid-analysis", "box", nas, None, 200, 80_000, backfill=False,
    )
    _, analysis_dir = collate.write_to_nas(
        session_dir, "sid-analysis", "box", nas, None, 200, 80_000, backfill=False, profile="analysis",
    )
    assert log_dir.name == "full"
    assert analysis_dir.name == "full--analysis"
    assert not (log_dir / "00-analytics.json").exists()
    assert (analysis_dir / "00-analytics.json").exists()
    assert 'profile: "analysis"' in (analysis_dir / "manifest.yaml").read_text(encoding="utf-8")
    assert "profile:" not in (log_dir / "manifest.yaml").read_text(encoding="utf-8")

    # index.yaml reads is_full_session from manifest (full--analysis is true; windowed is false).
    _, win_dir = collate.write_to_nas(
        session_dir, "sid-analysis", "box", nas, None, 200, 80_000,
        backfill=False, since=_ts("00:01:30"), profile="analysis",
    )
    index_by_dir = {e["dir"]: e for e in collate._read_index(nas / "box" / "sid-analysis")}
    assert index_by_dir["full"]["is_full_session"] is True
    assert index_by_dir["full--analysis"]["is_full_session"] is True
    assert index_by_dir[win_dir.name]["is_full_session"] is False


def test_secret_redaction_in_analysis_args_error_and_sidecar(tmp_path: Path) -> None:
    fake_tok = "ghp_" + "A" * 36
    boundary_tok = "ghp_" + "B" * 36
    fake_pw = "supersecret99"
    # Place boundary_tok across the 200-char command truncation boundary.
    padded_cmd = "x" * 185 + boundary_tok + " tail"
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "run"}},
        {
            "type": "assistant.message",
            "timestamp": _ts("00:01:01"),
            "data": {
                "toolRequests": [
                    {
                        "name": "powershell",
                        "toolCallId": "c1",
                        "arguments": {"command": f"curl -H {fake_tok} --data password={fake_pw}"},
                    },
                    {
                        "name": "powershell",
                        "toolCallId": "c2",
                        "arguments": {"command": padded_cmd},
                    },
                    {
                        "name": "mcp_login",
                        "toolCallId": "c3",
                        "arguments": {"nested": {"password": "synthetic-password-987", "access_token": "synthetic-tok-321"}},
                    },
                    {
                        "name": "powershell",
                        "toolCallId": "c4",
                        "arguments": {"command": "call-api"},
                    },
                ],
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:02"),
            "data": {
                "toolCallId": "c1",
                "success": False,
                "result": {"content": f"leak {fake_tok}"},
                "error": {"message": f"bad token {fake_tok}"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:03"),
            "data": {"toolCallId": "c2", "success": False, "result": "failed"},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:04"),
            "data": {
                "toolCallId": "c3",
                "success": False,
                "result": "",
                "error": {"password": "synthetic-password-99", "detail": {"api_key": "synthetic-key-42"}},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": _ts("00:01:05"),
            "data": {
                "toolCallId": "c4",
                "success": False,
                "result": {"content": '{"password": "synthetic-res-json-777"} ' + "z" * 180 + "gho_" + "C" * 36},
                "error": {"message": '{"password": "synthetic-json-err-987"}'},
            },
        },
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    out = tmp_path / "out"
    digest.build_session_digest(session_dir, out, max_tool_output=200, profile="analysis")
    sidecar_text = (out / "00-analytics.json").read_text(encoding="utf-8")
    turns_text = (out / "01-turns.md").read_text(encoding="utf-8")
    for leak in (
        fake_tok, fake_pw, boundary_tok, "ghp_BBBB",
        "synthetic-password-987", "synthetic-tok-321",
        "synthetic-password-99", "synthetic-key-42",
        "synthetic-json-err-987", "synthetic-res-json-777", "gho_CCCC",
    ):
        assert leak not in sidecar_text
        assert leak not in turns_text


def test_parallel_tool_completion_order_matches_markdown_and_sidecar(tmp_path: Path) -> None:
    # Requested as [edit1, view, edit2], completed as [view(ok), edit1(fail), edit2(fail)]
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "parallel"}},
        {
            "type": "assistant.message",
            "timestamp": _ts("00:01:01"),
            "data": {
                "toolRequests": [
                    {"name": "edit", "toolCallId": "e1", "arguments": {"path": "/a.py", "old_str": "a"}},
                    {"name": "view", "toolCallId": "v1", "arguments": {"path": "/b.py"}},
                    {"name": "edit", "toolCallId": "e2", "arguments": {"path": "/a.py", "old_str": "b"}},
                ],
            },
        },
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:02"), "data": {"toolCallId": "v1", "success": True, "result": "ok"}},
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:03"), "data": {"toolCallId": "e1", "success": False, "result": "err1"}},
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:04"), "data": {"toolCallId": "e2", "success": False, "result": "err2"}},
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    out = tmp_path / "out"
    res = digest.build_session_digest(session_dir, out, profile="analysis")
    assert res.analytics is not None
    assert "[RETRY-STREAK x2]" in (out / "01-turns.md").read_text(encoding="utf-8")
    assert res.analytics["retry_streaks"] == [
        {"tool": "edit", "length": 2, "start_turn": 1, "end_turn": 1, "recovered": False, "tool_call_ids": ["e1", "e2"]}
    ]


@pytest.mark.parametrize("order", ["legacy_first", "modern_first"])
def test_complementary_usage_merging_and_conflicts(tmp_path: Path, order: str) -> None:
    ev_legacy = {
        "type": "assistant.usage", "timestamp": _ts("00:01:02"),
        "data": {"apiCallId": "call-1", "model": "m-a", "inputTokens": 500, "outputTokens": 50},
    }
    ev_modern = {
        "type": "session.usage_record", "timestamp": _ts("00:01:03"),
        "data": {"usage": {"apiCallId": "call-1", "duration": 900, "copilotUsage": {"totalNanoAiu": 123456}}},
    }
    ev_conflict = {
        "type": "assistant.usage", "timestamp": _ts("00:01:04"),
        "data": {"apiCallId": "call-1", "inputTokens": 999},
    }
    pair = [ev_legacy, ev_modern] if order == "legacy_first" else [ev_modern, ev_legacy]
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "go"}},
        *pair,
        ev_conflict,
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    res = digest.build_session_digest(session_dir, tmp_path / "out", profile="analysis")
    assert res.analytics is not None
    s = res.analytics["summary"]
    assert s["api_calls"] == 1
    assert s["models"] == ["m-a"]
    assert s["input_tokens"] == 500
    assert s["output_tokens"] == 50
    assert s["api_ms"] == 900
    assert s["nano_aiu"] == 123456
    assert s["usage_conflicts"] == 1


def test_partial_usage_coverage_labeled_in_json_and_markdown(tmp_path: Path) -> None:
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "t1"}},
        {
            "type": "session.usage_record", "timestamp": _ts("00:01:01"),
            "data": {"usage": {"apiCallId": "c1", "model": "m1", "inputTokens": 200, "outputTokens": 40, "cacheReadTokens": 100, "duration": 500, "copilotUsage": {"totalNanoAiu": 150}}},
        },
        {
            "type": "assistant.usage", "timestamp": _ts("00:01:02"),
            "data": {"apiCallId": "c2", "model": "m1", "inputTokens": 300},
        },
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    out = tmp_path / "out"
    res = digest.build_session_digest(session_dir, out, profile="analysis")
    assert res.analytics is not None
    s = res.analytics["summary"]
    assert s["api_calls"] == 2
    assert s["measured_calls"]["input_tokens"] == 2
    assert s["measured_calls"]["output_tokens"] == 1
    assert s["measured_calls"]["api_ms"] == 1
    assert s["measured_calls"]["nano_aiu"] == 1
    assert s["cache_hit_ratio"] is None  # cache_read only measured on 1/2 calls
    turns_md = (out / "01-turns.md").read_text(encoding="utf-8")
    ctx_md = (out / "00-context.md").read_text(encoding="utf-8")
    assert "nano_aiu=150 (partial 1/2)" in turns_md
    assert "api_ms=500 (partial 1/2)" in turns_md
    assert "(partial 1/2)" in ctx_md


def test_compaction_completed_and_pending_counts(tmp_path: Path) -> None:
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "t1"}},
        {"type": "session.compaction_start", "timestamp": _ts("00:01:01"), "data": {"compactionAttemptId": "a1"}},
        {"type": "session.compaction_complete", "timestamp": _ts("00:01:02"), "data": {"compactionAttemptId": "a1", "success": True}},
        {"type": "session.compaction_start", "timestamp": _ts("00:01:05"), "data": {"compactionAttemptId": "a2"}},
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    res = digest.build_session_digest(session_dir, tmp_path / "out", profile="analysis")
    assert res.analytics is not None
    s = res.analytics["summary"]
    assert (s["compactions"], s["compactions_completed"], s["compactions_pending"]) == (2, 1, 1)


def test_bounded_analytics_retention_and_parse_events_analysis_meta(tmp_path: Path) -> None:
    events = _rich_events() + [
        {"type": "user.message", "timestamp": _ts("00:03:00"), "data": {"content": "t3"}},
        {"type": "user.message", "timestamp": _ts("00:04:00"), "data": {"content": "t4"}},
    ]
    session_dir = _write_session(tmp_path / "sess", events)

    # Bounded detail retention keeps exact summary counts and reports omitted items.
    res = digest.build_session_digest(
        session_dir, tmp_path / "bounded", profile="analysis", max_analytics_items=2,
    )
    assert res.analytics is not None
    assert res.analytics["summary"]["turns"] == 4
    assert len(res.analytics["turns"]) == 2
    assert res.analytics["truncation"]["truncated"] is True
    assert res.analytics["truncation"]["omitted"]["turns"] == 2
    assert res.analytics["truncation"]["omitted"]["failed_tools"] == 2

    # parse_events(profile="analysis") -> write_segments & format_digest preserve
    # pre-turn turn=0 markers and wall_ms even without explicit meta_source.
    parsed = collate.parse_events(session_dir, None, 200, profile="analysis")
    assert "analysis_meta" in parsed
    ws = digest.read_workspace(session_dir)
    out_from_parsed = tmp_path / "from_parsed"
    digest.write_segments(ws, parsed["session_start"], [], parsed["turns"], [], None, out_from_parsed, 80_000, 200, profile="analysis")
    sidecar = json.loads((out_from_parsed / "00-analytics.json").read_text(encoding="utf-8"))
    assert sidecar["summary"]["instruction_updates"] == 1
    assert sidecar["instruction_updates"][0]["turn"] == 0
    assert sidecar["summary"]["wall_ms"] == 240_000
    rendered = digest.format_digest(ws, parsed["session_start"], [], parsed["turns"], [], None, 100_000, profile="analysis")
    assert "- **Instruction updates:** 1" in rendered


def test_cross_turn_usage_dedup_subagent_counts_tool_coverage_and_anon_compaction(tmp_path: Path) -> None:
    events = [
        # Pre-turn anonymous compaction start paired with Turn 1 anonymous complete
        {"type": "session.compaction_start", "timestamp": _ts("00:00:05"), "data": {}},
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "t1"}},
        {"type": "session.compaction_complete", "timestamp": _ts("00:01:01"), "data": {"success": True}},
        {
            "type": "assistant.message", "timestamp": _ts("00:01:02"),
            "data": {"toolRequests": [
                {"name": "view", "toolCallId": "v1", "arguments": {"path": "/a"}},
                {"name": "view", "toolCallId": "v2", "arguments": {"path": "/b"}},
            ]},
        },
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:03"), "data": {"toolCallId": "v1", "success": True, "durationMs": 100, "result": "ok"}},
        {"type": "tool.execution_complete", "timestamp": _ts("00:01:04"), "data": {"toolCallId": "v2", "success": True, "result": "ok"}},
        {"type": "assistant.usage", "timestamp": _ts("00:01:05"), "data": {"apiCallId": "cross-1", "model": "m1", "inputTokens": 100}},
        {"type": "subagent.started", "timestamp": _ts("00:01:06"), "data": {"toolCallId": "sa-1", "agentName": "explore"}},
        {"type": "subagent.completed", "timestamp": _ts("00:01:07"), "data": {"toolCallId": "sa-1", "agentName": "explore"}},
        {"type": "subagent.started", "timestamp": _ts("00:01:08"), "data": {"toolCallId": "sa-2", "agentName": "explore"}},
        {"type": "subagent.completed", "timestamp": _ts("00:01:09"), "data": {"toolCallId": "sa-2", "agentName": "explore"}},
        # Turn 2: delayed complementary usage for cross-1 + second call with only cacheReadTokens (unpaired)
        {"type": "user.message", "timestamp": _ts("00:02:00"), "data": {"content": "t2"}},
        {"type": "session.usage_record", "timestamp": _ts("00:02:01"), "data": {"usage": {"apiCallId": "cross-1", "duration": 400, "copilotUsage": {"totalNanoAiu": 777}}}},
        {"type": "assistant.usage", "timestamp": _ts("00:02:02"), "data": {"apiCallId": "call-2", "model": "m1", "cacheReadTokens": 50}},
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    out = tmp_path / "out"
    res = digest.build_session_digest(session_dir, out, profile="analysis", max_analytics_items=1)
    assert res.analytics is not None
    s = res.analytics["summary"]
    # Pre-turn anonymous start paired with Turn 1 anonymous complete -> 1 completed, 0 pending
    assert (s["compactions"], s["compactions_completed"], s["compactions_pending"]) == (1, 1, 0)
    # Cross-turn duplicate call-1 merged (2 total calls, not 3), Turn 2 has only call-2 (1 call)
    assert s["api_calls"] == 2 and s["api_ms"] == 400 and s["nano_aiu"] == 777
    assert res.analytics["models"]["m1"]["nano_aiu"] == 777
    # Unpaired inputTokens (call 1) + cacheReadTokens (call 2) must leave cache_hit_ratio None
    assert s["cache_hit_ratio"] is None
    # Mixed timed/untimed tools report partial coverage in JSON and Markdown
    assert s["measured_tool_duration_calls"] == 1 and res.analytics["tools"]["view"]["measured_duration_calls"] == 1
    assert "Total tool duration:** 100ms (partial 1/2)" in (out / "00-context.md").read_text(encoding="utf-8")
    # Subagent lineage count is independent of detail retention (both segmented cap=1 and stdout max_items=0)
    assert s["subagent_count"] == 2
    assert res.analytics["truncation"]["omitted"]["subagents"] == 1
    stdout_md = digest.render_session_digest(session_dir, profile="analysis")
    assert "- **Subagents:** 2" in stdout_md
    assert "Total tool duration:** 100ms (partial 1/2)" in stdout_md


def test_pre_turn_complementary_usage_late_model_and_dedup_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        # Pre-turn call completed with duration in Turn 1 (must not double-count!)
        {"type": "assistant.usage", "timestamp": _ts("00:00:05"), "data": {"apiCallId": "pre-1", "model": "m-pre", "inputTokens": 50}},
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "t1"}},
        {"type": "session.usage_record", "timestamp": _ts("00:01:01"), "data": {"usage": {"apiCallId": "pre-1", "duration": 400}}},
        # Turn 1 call without model, later enriched with model + duration in Turn 2
        {"type": "assistant.usage", "timestamp": _ts("00:01:02"), "data": {"apiCallId": "c-late", "inputTokens": 500}},
        {"type": "user.message", "timestamp": _ts("00:02:00"), "data": {"content": "t2"}},
        {"type": "session.usage_record", "timestamp": _ts("00:02:01"), "data": {"usage": {"apiCallId": "c-late", "model": "m-late", "duration": 300}}},
    ]
    session_dir = _write_session(tmp_path / "sess", events)
    res = digest.build_session_digest(session_dir, tmp_path / "out", profile="analysis")
    assert res.analytics is not None
    s = res.analytics["summary"]
    assert s["api_calls"] == 2 and s["api_ms"] == 700 and s["measured_calls"]["api_ms"] == 2
    assert res.analytics["models"]["m-pre"]["api_ms"] == 400
    assert res.analytics["models"]["m-late"]["api_calls"] == 1
    assert res.analytics["models"]["m-late"]["input_tokens"] == 500
    assert res.analytics["models"]["m-late"]["api_ms"] == 300
    assert res.analytics["truncation"]["incomplete_accounting"] == {"late_usage_reconciliations": 1}

    monkeypatch.setattr(turn_stream, "_MAX_SEEN_API_CALLS", 1)
    evict_res = digest.build_session_digest(session_dir, tmp_path / "evict", profile="analysis")
    assert evict_res.analytics is not None
    assert evict_res.analytics["truncation"]["truncated"] is True
    assert evict_res.analytics["truncation"]["incomplete_accounting"]["usage_dedup_evictions"] >= 1
    assert "- **Incomplete accounting:**" in (tmp_path / "evict" / "00-context.md").read_text(encoding="utf-8")
    assert "- **Incomplete accounting:**" in digest.render_session_digest(session_dir, profile="analysis")


def test_late_turn_usage_late_tool_completion_and_analysis_backfill(tmp_path: Path) -> None:
    # 1) Late cross-turn usage + late cross-turn tool failure/duration
    events = [
        {"type": "user.message", "timestamp": _ts("00:01:00"), "data": {"content": "t1"}},
        {"type": "assistant.message", "timestamp": _ts("00:01:01"), "data": {"toolRequests": [{"name": "powershell", "toolCallId": "bg-1", "arguments": {"command": "slow"}}]}},
        {"type": "tool.execution_start", "timestamp": _ts("00:01:02.000"), "data": {"toolCallId": "bg-1", "toolName": "powershell"}},
        {"type": "assistant.usage", "timestamp": _ts("00:01:02"), "data": {"apiCallId": "u1", "inputTokens": 500}},
        {"type": "user.message", "timestamp": _ts("00:02:00"), "data": {"content": "t2"}},
        {"type": "tool.execution_complete", "timestamp": _ts("00:02:02.500"), "data": {"toolCallId": "bg-1", "success": False, "result": "timed out"}},
        {"type": "session.usage_record", "timestamp": _ts("00:02:03"), "data": {"usage": {"apiCallId": "u1", "model": "m-late", "duration": 350}}},
    ]
    state_root = tmp_path / "state"
    prev_dir = _write_session(state_root / "prev-sess", events[:4])
    (prev_dir / "workspace.yaml").write_text("id: prev-sess\ncwd: /repo\ncreated_at: 2026-02-01T00:00:00Z\n", encoding="utf-8")
    curr_dir = _write_session(state_root / "curr-sess", events)
    (curr_dir / "workspace.yaml").write_text("id: curr-sess\ncwd: /repo\ncreated_at: 2026-02-01T00:01:00Z\n", encoding="utf-8")

    out = tmp_path / "out"
    res = digest.build_session_digest(curr_dir, out, profile="analysis")
    assert res.analytics is not None
    assert res.analytics["turns"][0]["models"] == ["m-late"] and res.analytics["turns"][0]["api_ms"] == 350
    assert res.analytics["truncation"]["incomplete_accounting"]["late_usage_reconciliations"] == 1
    assert res.analytics["summary"]["failed_tool_calls"] == 1 and res.analytics["summary"]["tool_duration_ms"] == 60_500
    assert res.analytics["failed_tools"][0]["turn"] == 1 and res.analytics["failed_tools"][0]["completed_turn"] == 2
    assert "(from Turn 1)" in (out / "01-turns.md").read_text(encoding="utf-8")
    # Default log profile remains unchanged (no late_tool_completions key)
    assert "late_tool_completions" not in collate.parse_events(curr_dir, None, 200)["turns"][1]

    # 2) --nas --profile analysis backfills prev-sess with full--analysis even if full/ (log) exists
    nas = tmp_path / "nas"
    collate.write_to_nas(prev_dir, "prev-sess", "box", nas, None, 200, 80_000, backfill=False, profile="log")
    collate.write_to_nas(curr_dir, "curr-sess", "box", nas, None, 200, 80_000, backfill=True, profile="analysis")
    assert (nas / "box" / "prev-sess" / "full--analysis" / "00-analytics.json").exists()

