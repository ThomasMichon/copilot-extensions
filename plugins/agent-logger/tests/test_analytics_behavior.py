"""Tests for analytics schema v3 behavioral signal extractors and aggregation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_logger.analytics import (
    SESSION_ANALYTICS_VERSION,
    analyze_session,
    load_rate_card,
)
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_report import build_report, render_markdown_report


def _write_session(state_root: Path, sid: str, events: list[dict[str, Any]]) -> Path:
    sdir = state_root / sid
    sdir.mkdir(parents=True, exist_ok=True)
    with (sdir / "events.jsonl").open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    return sdir


def _v3_rich_events(sid: str = "sess-v3-1") -> list[dict[str, Any]]:
    return [
        {
            "type": "session.start",
            "timestamp": "2026-12-20T10:00:00Z",
            "data": {
                "sessionId": sid,
                "startTime": "2026-12-20T10:00:00Z",
                "selectedModel": "model-alpha",
                "reasoningEffort": "medium",
                "context": {"cwd": "/src/demo", "repository": "acme/demo"},
            },
        },
        {
            "type": "session.usage_checkpoint",
            "timestamp": "2026-12-20T10:00:01Z",
            "data": {
                "modelCacheState": [{"modelId": "model-alpha", "cacheTtlSeconds": 300}],
                "promptCacheBreakState": [
                    {"conversation": "main", "pendingRewriteSources": []}
                ],
            },
        },
        # Initial human prompt
        {
            "type": "user.message",
            "timestamp": "2026-12-20T10:00:02Z",
            "data": {"content": "Fix the bug in secret_path/app.py", "delivery": "idle"},
        },
        # Follow-up human correction within 60s -> short-interval correction burst + mid-turn steer
        {
            "type": "user.message",
            "timestamp": "2026-12-20T10:01:00Z",
            "data": {"content": "Also check edge cases", "delivery": "steering"},
        },
        # Automated schedule + peer messages (must NOT leak schedule ID or peer UUID)
        {
            "type": "user.message",
            "timestamp": "2026-12-20T10:01:10Z",
            "data": {
                "content": "tick",
                "source": "schedule-42",
                "delivery": "queued",
            },
        },
        {
            "type": "user.message",
            "timestamp": "2026-12-20T10:01:15Z",
            "data": {
                "content": "peer msg",
                "source": "agent-11111111-2222-3333-4444-555555555555",
                "delivery": "queued",
            },
        },
        {
            "type": "session.mode_changed",
            "timestamp": "2026-12-20T10:01:20Z",
            "data": {"newMode": "autopilot"},
        },
        {
            "type": "assistant.turn_start",
            "timestamp": "2026-12-20T10:01:21Z",
            "data": {"turnId": "1", "agentMode": "autopilot"},
        },
        # Call 1: warm cache write
        {
            "id": "u1",
            "type": "session.usage_record",
            "timestamp": "2026-12-20T10:01:25Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u1"},
                    "model": "model-alpha",
                    "inputTokens": 20000,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 15000,
                    "outputTokens": 500,
                    "duration": 1000,
                    "cacheExpiresAt": "2026-12-20T10:06:25Z",
                }
            },
        },
        # Matching assistant.usage fallback event (must not double-count breaks/filters)
        {
            "id": "fb1",
            "type": "assistant.usage",
            "timestamp": "2026-12-20T10:01:25Z",
            "data": {
                "model": "model-alpha",
                "inputTokens": 20000,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 15000,
                "outputTokens": 500,
                "contentFilterTriggered": True,
            },
        },
        # Call 2: after TTL expiry -> ttl_expired cache break (wasted_cw += 18000) + content filter
        {
            "id": "u2",
            "type": "session.usage_record",
            "timestamp": "2026-12-20T10:08:00Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u2"},
                    "model": "model-alpha",
                    "inputTokens": 22000,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 18000,
                    "outputTokens": 400,
                    "duration": 1200,
                    "contentFilterTriggered": True,
                }
            },
        },
        # Compaction -> next call causes compaction_or_rollover break
        {
            "type": "session.compaction_complete",
            "timestamp": "2026-12-20T10:08:30Z",
            "data": {"success": True, "tokensRemoved": 10000},
        },
        {
            "id": "u3",
            "type": "session.usage_record",
            "timestamp": "2026-12-20T10:09:00Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u3"},
                    "model": "model-alpha",
                    "inputTokens": 14000,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 12000,
                    "outputTokens": 300,
                    "duration": 1000,
                }
            },
        },
        # Prompt rewrite via usage_checkpoint pendingRewriteSources
        {
            "type": "session.usage_checkpoint",
            "timestamp": "2026-12-20T10:09:05Z",
            "data": {
                "promptCacheBreakState": [
                    {
                        "conversation": "main",
                        "pendingRewriteSources": ["system_instructions"],
                    }
                ]
            },
        },
        # Mid-session model + effort switch
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:09:10Z",
            "data": {
                "previousModel": "model-alpha",
                "newModel": "model-beta",
                "previousReasoningEffort": "medium",
                "reasoningEffort": "high",
                "source": "user",
            },
        },
        # ask_user while in autopilot + operator denial response
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:09:20Z",
            "data": {"toolCallId": "tc-ask", "toolName": "ask_user", "arguments": {}},
        },
        {
            "type": "human_response.recorded",
            "timestamp": "2026-12-20T10:09:25Z",
            "data": {
                "toolCallId": "tc-ask",
                "actor": "user",
                "response": {"responseKind": "ask_user", "action": "decline"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:09:26Z",
            "data": {"toolCallId": "tc-ask", "success": True},
        },
        # Sync shell with non-zero exit + sandbox/permission denials
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:09:30Z",
            "data": {
                "toolCallId": "tc-sh1",
                "toolName": "powershell",
                "arguments": {"command": "pytest"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:09:35Z",
            "data": {
                "toolCallId": "tc-sh1",
                "success": False,
                "shellExecution": {"exitCode": 1},
                "sandboxEnforcement": {"decisionCount": 1, "deniedCount": 1},
                "error": {"message": "Permission denied by operator"},
            },
        },
        # Async shell launched cleanly and never stopped
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:09:36Z",
            "data": {
                "toolCallId": "tc-async-1",
                "toolName": "powershell",
                "arguments": {"command": "sleep 60", "mode": "async", "shellId": "sh-bg-1"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:09:37Z",
            "data": {
                "toolCallId": "tc-async-1",
                "success": True,
                "shellExecution": {"shellId": "sh-bg-1"},
            },
        },
        # File edit with private path (path MUST NOT leak into output JSON)
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:09:40Z",
            "data": {"toolCallId": "tc-edit", "toolName": "edit", "arguments": {}},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:09:41Z",
            "data": {
                "toolCallId": "tc-edit",
                "success": True,
                "fileEdits": [{"path": "/private/secret/repo/app.py", "kind": "edit"}],
            },
        },
        # Warnings, errors, refusal & false-blocker assistant pre-tags
        {
            "type": "session.warning",
            "timestamp": "2026-12-20T10:09:42Z",
            "data": {"warningType": "interrupted_tools", "message": "raw warning"},
        },
        {
            "type": "session.error",
            "timestamp": "2026-12-20T10:09:43Z",
            "data": {"errorType": "execution", "message": "raw error"},
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-12-20T10:09:44Z",
            "data": {"content": "I'm sorry, but I cannot assist with that request."},
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-12-20T10:09:45Z",
            "data": {
                "content": (
                    "I don't have access to your files, please run this command manually."
                )
            },
        },
        # Schedules: 2 created, 1 cancelled -> 1 uncancelled
        {
            "type": "session.schedule_created",
            "timestamp": "2026-12-20T10:09:46Z",
            "data": {"id": 1, "recurring": True},
        },
        {
            "type": "session.schedule_created",
            "timestamp": "2026-12-20T10:09:47Z",
            "data": {"id": 2, "recurring": True},
        },
        {
            "type": "session.schedule_cancelled",
            "timestamp": "2026-12-20T10:09:48Z",
            "data": {"id": 1},
        },
        # Subagents: 3 started -> 1 completed, 1 failed, 1 orphaned
        {
            "type": "subagent.started",
            "timestamp": "2026-12-20T10:09:50Z",
            "data": {"toolCallId": "sub-1", "agentType": "explore"},
        },
        {
            "type": "subagent.completed",
            "timestamp": "2026-12-20T10:09:55Z",
            "data": {
                "toolCallId": "sub-1",
                "totalTokens": 1000,
                "totalToolCalls": 2,
                "durationMs": 5000,
            },
        },
        {
            "type": "subagent.started",
            "timestamp": "2026-12-20T10:09:56Z",
            "data": {"toolCallId": "sub-2", "agentType": "general-purpose"},
        },
        {
            "type": "subagent.failed",
            "timestamp": "2026-12-20T10:09:58Z",
            "data": {"toolCallId": "sub-2", "agentType": "general-purpose"},
        },
        {
            "type": "subagent.started",
            "timestamp": "2026-12-20T10:09:59Z",
            "data": {"toolCallId": "sub-3", "agentType": "explore"},
        },
        {
            "type": "session.task_complete",
            "timestamp": "2026-12-20T10:10:00Z",
            "data": {"success": True, "summary": "done"},
        },
        {
            "type": "assistant.turn_end",
            "timestamp": "2026-12-20T10:10:01Z",
            "data": {"turnId": "1"},
        },
        {
            "type": "session.shutdown",
            "timestamp": "2026-12-20T10:10:02Z",
            "data": {
                "codeChanges": {
                    "filesModified": [
                        "/private/secret/repo/app.py",
                        "/private/secret/repo/test.py",
                    ],
                    "linesAdded": 42,
                    "linesRemoved": 7,
                }
            },
        },
    ]


def test_v3_behavioral_signals_are_extracted_accurately_and_content_free(tmp_path: Path) -> None:
    sdir = _write_session(tmp_path / "session-state", "sess-v3-1", _v3_rich_events())
    doc = analyze_session(sdir, machine="host-a")

    assert doc["version"] == SESSION_ANALYTICS_VERSION == 3
    beh = doc["behavior"]

    # 1. Prompt cache stability (u2 ttl_expired + u3 compaction_or_rollover; fb1 ignored)
    cs = beh["cache_stability"]
    assert cs["cache_break_count"] == 2
    assert cs["breaks_by_model"] == {"model-alpha": 2}
    assert cs["breaks_by_reason"] == {"compaction_or_rollover": 1, "ttl_expired": 1}
    assert cs["rewrite_sources"] == {"system_instructions": 1}
    assert cs["estimated_wasted_cache_write_tokens"] == 30_000

    # 2. Model & effort switches
    ms = beh["model_switches"]
    assert ms["switch_count"] == 1
    assert ms["effort_switch_count"] == 1
    assert ms["transitions"] == {"model-alpha->model-beta": 1}
    assert ms["switched_away_from"] == {"model-alpha": 1}
    assert ms["by_source"] == {"user": 1}

    # 3. Human interruptions & denials (ask_user in autopilot + decline + permission denial)
    hi = beh["human_interruptions"]
    assert hi["ask_user_count"] == 1
    assert hi["ask_user_in_autopilot_count"] == 1
    assert hi["human_response_count"] == 1
    assert hi["operator_denial_count"] == 2
    assert hi["interruption_rate_per_turn"] == 3.0

    # 4. Code output
    co = beh["code_output"]
    assert co["files_modified_count"] == 2
    assert co["lines_added"] == 42
    assert co["lines_removed"] == 7
    assert co["file_edit_events"] == 1
    assert co["task_complete_count"] == 1
    assert co["task_complete_success_count"] == 1
    assert co["has_code_changes"] is True
    assert co["zero_code_change_high_spend"] is False

    # 5. Friction
    fr = beh["friction"]
    assert fr["warnings_total"] == 1
    assert fr["warnings_by_type"] == {"interrupted_tools": 1}
    assert fr["errors_total"] == 1
    assert fr["errors_by_type"] == {"execution": 1}
    assert fr["content_filter_triggered_count"] == 1
    assert fr["sandbox_denial_count"] == 1
    assert fr["permission_denial_count"] == 1
    assert fr["shell_calls"] == 1
    assert fr["shell_nonzero_exits"] == 1
    assert fr["shell_nonzero_exit_rate"] == 1.0
    assert fr["refusal_pretag_count"] == 1
    assert fr["false_blocker_pretag_count"] == 1

    # 6. Operator cadence
    oc = beh["operator_cadence"]
    assert oc["human_message_count"] == 2
    assert oc["initial_prompt_count"] == 1
    assert oc["followup_steer_count"] == 1
    assert oc["mid_turn_steering_count"] == 1
    assert oc["short_interval_correction_bursts"] == 1
    assert oc["automated_message_count"] == 2
    assert oc["automated_by_source"] == {"agent-peer": 1, "schedule": 1}

    # 7. Dangling local obligations (failed vs orphaned subagents tracked distinctly)
    do = beh["dangling_obligations"]
    assert do["schedules_created"] == 2
    assert do["schedules_cancelled"] == 1
    assert do["uncancelled_schedule_count"] == 1
    assert do["failed_subagent_count"] == 1
    assert do["orphaned_subagent_count"] == 1
    assert do["async_shells_started"] == 1
    assert do["async_shells_stopped"] == 0
    assert do["unstopped_async_shells"] == 1
    assert doc["subagents"]["started"] == 3
    assert doc["subagents"]["completed"] == 1
    assert doc["subagents"]["failed"] == 1
    assert doc["subagents"]["orphaned"] == 1
    assert doc["subagents"]["uncompleted"] == 2

    # Strictly content-free: no private file paths, prompt prose, or peer UUIDs exported.
    serialized = json.dumps(doc)
    assert "secret_path" not in serialized
    assert "/private/secret" not in serialized
    assert "11111111-2222-3333-4444-555555555555" not in serialized
    assert "I'm sorry" not in serialized
    assert "schedule-42" not in serialized


def test_v3_zero_code_change_high_spend_and_report_aggregation(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    _write_session(corpus / "host-a" / "session-state", "sess-v3-1", _v3_rich_events("sess-v3-1"))
    # Second session: high token spend (>= 500k) with zero code changes
    _write_session(
        corpus / "host-a" / "session-state",
        "sess-v3-zero",
        [
            {
                "type": "session.start",
                "timestamp": "2026-12-20T12:00:00Z",
                "data": {"sessionId": "sess-v3-zero", "selectedModel": "model-alpha"},
            },
            {
                "type": "assistant.turn_start",
                "timestamp": "2026-12-20T12:00:01Z",
                "data": {"turnId": "1"},
            },
            {
                "id": "uz1",
                "type": "session.usage_record",
                "timestamp": "2026-12-20T12:00:05Z",
                "data": {
                    "usage": {
                        "accounting": {"usageId": "uz1"},
                        "model": "model-alpha",
                        "inputTokens": 550000,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "outputTokens": 2000,
                        "duration": 5000,
                    }
                },
            },
            {
                "type": "assistant.turn_end",
                "timestamp": "2026-12-20T12:00:06Z",
                "data": {"turnId": "1"},
            },
        ],
    )

    rates = tmp_path / "rates.json"
    rates.write_text(
        json.dumps({
            "schema": "agent-logger.rate-card",
            "version": 1,
            "currency": "USD",
            "models": {
                "model-alpha": {
                    "input_per_1m": 4.0,
                    "cache_read_per_1m": 0.4,
                    "cache_write_per_1m": 5.0,
                    "output_per_1m": 20.0,
                }
            },
        }),
        encoding="utf-8",
    )
    out_dir = tmp_path / "analytics"
    compile_daily_analytics(
        out_dir=out_dir,
        corpus_root=corpus,
        rate_card=load_rate_card(rates),
    )
    report = build_report(out_dir)
    beh = report["behavior"]
    assert beh["sessions_with_behavior"] == 2
    assert beh["code_output"]["sessions_with_code_changes"] == 1
    assert beh["code_output"]["zero_code_change_high_spend_sessions"] == 1
    assert beh["model_switches"]["switch_count"] == 1
    assert beh["model_switches"]["switch_away_rate_by_model"]["model-alpha"] == 0.5
    assert beh["dangling_obligations"]["failed_subagent_count"] == 1
    assert beh["dangling_obligations"]["orphaned_subagent_count"] == 1
    assert beh["dangling_obligations"]["uncancelled_schedule_count"] == 1

    md = render_markdown_report(report)
    assert "## Behavioral Signals (v3)" in md
    assert "Cache stability" in md
    assert "Dangling obligations" in md


def test_v3_review_regressions_labels_child_model_orphans_shells_schedules_and_sign(
    tmp_path: Path,
) -> None:
    private_path = "/private/repo/app.py"
    raw_uuid = "99999999-aaaa-bbbb-cccc-dddddddddddd"
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "timestamp": "2026-12-20T10:00:00Z",
            "data": {"sessionId": "sess-reg", "selectedModel": "root-model"},
        },
        # Path & UUID values in metadata fields must collapse to "other"
        {
            "type": "session.usage_checkpoint",
            "timestamp": "2026-12-20T10:00:01Z",
            "data": {
                "promptCacheBreakState": [
                    {"conversation": "main", "pendingRewriteSources": [private_path, raw_uuid]}
                ]
            },
        },
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:02Z",
            "data": {
                "previousModel": "root-model",
                "newModel": "root-model-2",
                "source": private_path,
            },
        },
        # Child-scoped model change must NOT overwrite root selected_model or switch_count
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:03Z",
            "data": {
                "parentToolCallId": "sub-call-1",
                "previousModel": "root-model-2",
                "newModel": "child-only-model",
                "source": "auto",
            },
        },
        {
            "type": "session.warning",
            "timestamp": "2026-12-20T10:00:04Z",
            "data": {"warningType": private_path},
        },
        {
            "type": "session.error",
            "timestamp": "2026-12-20T10:00:05Z",
            "data": {"errorType": raw_uuid},
        },
        {
            "type": "human_response.recorded",
            "timestamp": "2026-12-20T10:00:06Z",
            "data": {"response": {"responseKind": private_path}},
        },
        # Negative signed shell exit code (-9 SIGKILL) must count as non-zero exit
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:10Z",
            "data": {"toolCallId": "tc-sigkill", "toolName": "bash", "arguments": {}},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:11Z",
            "data": {
                "toolCallId": "tc-sigkill",
                "success": False,
                "shellExecution": {"exitCode": -9},
            },
        },
        # Async shells: start sh-a and sh-b; fail stop on sh-a; succeed stop on sh-b twice
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:20Z",
            "data": {
                "toolCallId": "tc-a",
                "toolName": "bash",
                "arguments": {"mode": "async", "shellId": "sh-a"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:21Z",
            "data": {"toolCallId": "tc-a", "success": True, "shellExecution": {"shellId": "sh-a"}},
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:22Z",
            "data": {
                "toolCallId": "tc-b",
                "toolName": "bash",
                "arguments": {"mode": "async", "shellId": "sh-b"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:23Z",
            "data": {"toolCallId": "tc-b", "success": True, "shellExecution": {"shellId": "sh-b"}},
        },
        # Failed stop on sh-a must NOT retire sh-a
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:24Z",
            "data": {
                "toolCallId": "tc-stop-a-fail",
                "toolName": "stop_bash",
                "arguments": {"shellId": "sh-a"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:25Z",
            "data": {"toolCallId": "tc-stop-a-fail", "success": False},
        },
        # Duplicate successful stops on sh-b must retire ONLY sh-b, leaving sh-a unstopped
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:26Z",
            "data": {
                "toolCallId": "tc-stop-b-1",
                "toolName": "stop_bash",
                "arguments": {"shellId": "sh-b"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:27Z",
            "data": {"toolCallId": "tc-stop-b-1", "success": True},
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:28Z",
            "data": {
                "toolCallId": "tc-stop-b-2",
                "toolName": "stop_bash",
                "arguments": {"shellId": "sh-b"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:29Z",
            "data": {"toolCallId": "tc-stop-b-2", "success": True},
        },
        # Subagents: start sub-A, then fail unrelated sub-B -> sub-A must stay orphaned
        {
            "type": "subagent.started",
            "timestamp": "2026-12-20T10:00:30Z",
            "data": {"toolCallId": "sub-A", "agentType": "explore"},
        },
        {
            "type": "subagent.failed",
            "timestamp": "2026-12-20T10:00:31Z",
            "data": {"toolCallId": "sub-B", "agentType": "explore"},
        },
        # Schedule using scheduleId (create + cancel) -> 0 uncancelled
        {
            "type": "session.schedule_created",
            "timestamp": "2026-12-20T10:00:32Z",
            "data": {"scheduleId": "sched-77"},
        },
        {
            "type": "session.schedule_cancelled",
            "timestamp": "2026-12-20T10:00:33Z",
            "data": {"scheduleId": "sched-77"},
        },
    ]

    sdir = _write_session(tmp_path / "session-state", "sess-reg", events)
    doc = analyze_session(sdir, machine="host-a")
    beh = doc["behavior"]

    assert doc["selected_model"] == "root-model-2"
    assert beh["model_switches"]["switch_count"] == 1
    assert beh["model_switches"]["by_source"] == {"other": 1}
    assert beh["cache_stability"]["rewrite_sources"] == {"other": 2}
    assert beh["friction"]["warnings_by_type"] == {"other": 1}
    assert beh["friction"]["errors_by_type"] == {"other": 1}
    assert beh["human_interruptions"]["human_responses_by_kind"] == {"other": 1}
    assert beh["friction"]["shell_calls"] == 1
    assert beh["friction"]["shell_nonzero_exits"] == 1
    assert beh["dangling_obligations"]["async_shells_started"] == 2
    assert beh["dangling_obligations"]["async_shells_stopped"] == 1
    assert beh["dangling_obligations"]["unstopped_async_shells"] == 1
    assert beh["dangling_obligations"]["orphaned_subagent_count"] == 1
    assert beh["dangling_obligations"]["failed_subagent_count"] == 1
    assert beh["dangling_obligations"]["uncancelled_schedule_count"] == 0

    serialized = json.dumps(doc)
    assert private_path not in serialized
    assert raw_uuid not in serialized


def test_v3_repricing_zero_code_high_spend_and_windowed_lifetime_denominators(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    # Multi-day zero-code session: 120k output tokens (< 500k tokens).
    # Day 1 uses model-alpha then switches to model-beta; Day 2 has 1 turn on model-beta.
    _write_session(
        corpus / "host-a" / "session-state",
        "sess-pricing-window",
        [
            {
                "type": "session.start",
                "timestamp": "2026-12-19T10:00:00Z",
                "data": {"sessionId": "sess-pricing-window", "selectedModel": "model-alpha"},
            },
            {
                "type": "assistant.turn_start",
                "timestamp": "2026-12-19T10:00:01Z",
                "data": {"turnId": "1"},
            },
            {
                "id": "u-d1",
                "type": "session.usage_record",
                "timestamp": "2026-12-19T10:00:05Z",
                "data": {
                    "usage": {
                        "accounting": {"usageId": "u-d1"},
                        "model": "model-alpha",
                        "inputTokens": 1000,
                        "outputTokens": 120000,
                        "duration": 2000,
                    }
                },
            },
            {
                "type": "tool.execution_start",
                "timestamp": "2026-12-19T10:00:06Z",
                "data": {"toolCallId": "tc-ask-1", "toolName": "ask_user", "arguments": {}},
            },
            {
                "type": "tool.execution_complete",
                "timestamp": "2026-12-19T10:00:07Z",
                "data": {"toolCallId": "tc-ask-1", "success": True},
            },
            {
                "type": "session.model_change",
                "timestamp": "2026-12-19T10:00:08Z",
                "data": {
                    "previousModel": "model-alpha",
                    "newModel": "model-beta",
                    "source": "user",
                },
            },
            {
                "type": "assistant.turn_end",
                "timestamp": "2026-12-19T10:00:10Z",
                "data": {"turnId": "1"},
            },
            {
                "type": "assistant.turn_start",
                "timestamp": "2026-12-20T10:00:01Z",
                "data": {"turnId": "2"},
            },
            {
                "id": "u-d2",
                "type": "session.usage_record",
                "timestamp": "2026-12-20T10:00:05Z",
                "data": {
                    "usage": {
                        "accounting": {"usageId": "u-d2"},
                        "model": "model-beta",
                        "inputTokens": 1000,
                        "outputTokens": 1000,
                        "duration": 1000,
                    }
                },
            },
            {
                "type": "assistant.turn_end",
                "timestamp": "2026-12-20T10:00:10Z",
                "data": {"turnId": "2"},
            },
        ],
    )

    expensive_rates = tmp_path / "expensive.json"
    expensive_rates.write_text(
        json.dumps({
            "schema": "agent-logger.rate-card",
            "version": 1,
            "currency": "USD",
            "models": {
                "model-alpha": {"input_per_1m": 4.0, "output_per_1m": 20.0},
                "model-beta": {"input_per_1m": 4.0, "output_per_1m": 20.0},
            },
        }),
        encoding="utf-8",
    )
    cheap_rates = tmp_path / "cheap.json"
    cheap_rates.write_text(
        json.dumps({
            "schema": "agent-logger.rate-card",
            "version": 1,
            "currency": "USD",
            "models": {
                "model-alpha": {"input_per_1m": 0.5, "output_per_1m": 2.0},
                "model-beta": {"input_per_1m": 0.5, "output_per_1m": 2.0},
            },
        }),
        encoding="utf-8",
    )

    out_dir = tmp_path / "analytics"
    # Compile with expensive card -> 120k output * $20/1M = $2.40 >= $2.00 -> flagged True
    compile_daily_analytics(
        out_dir=out_dir,
        corpus_root=corpus,
        rate_card=load_rate_card(expensive_rates),
    )
    idx = json.loads((out_dir / "rollups" / "sessions-index.json").read_text(encoding="utf-8"))
    assert idx["sessions"][0]["behavior"]["code_output"]["zero_code_change_high_spend"] is True

    # Report-time override with cheap card drops cost to ~$0.24 < $2.00 -> unflagged (0)
    cheap_report = build_report(out_dir, rate_card=load_rate_card(cheap_rates))
    assert cheap_report["behavior"]["code_output"]["zero_code_change_high_spend_sessions"] == 0

    # Recompile with cheap card (unflagged), then override at report time with expensive card -> 1
    compile_daily_analytics(
        out_dir=out_dir,
        corpus_root=corpus,
        rate_card=load_rate_card(cheap_rates),
    )
    idx_path = out_dir / "rollups" / "sessions-index.json"
    idx_cheap = json.loads(idx_path.read_text(encoding="utf-8"))
    cheap_co = idx_cheap["sessions"][0]["behavior"]["code_output"]
    assert cheap_co["zero_code_change_high_spend"] is False
    exp_report = build_report(out_dir, rate_card=load_rate_card(expensive_rates))
    assert exp_report["behavior"]["code_output"]["zero_code_change_high_spend_sessions"] == 1

    # Window-scoped report for Day 2 ONLY still uses lifetime turns (2, not 1) and
    # preserves lifetime model-alpha presence for switch_away_rate_by_model.
    day2_report = build_report(out_dir, since="2026-12-20", until="2026-12-20")
    assert day2_report["turns"] == 1
    assert day2_report["behavior"]["human_interruptions"]["interruption_rate_per_turn"] == 0.5
    assert day2_report["behavior"]["model_switches"]["switch_away_rate_by_model"] == {
        "model-alpha": 1.0
    }


def test_v3_case_sensitive_paths_first_use_model_switch_break_and_caps(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import agent_logger.analytics_behavior as beh_mod

    # Verify case-sensitive file edits (/repo/Foo.py vs /repo/foo.py) and
    # first-use A->B model-switch cache break detection.
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "timestamp": "2026-12-20T10:00:00Z",
            "data": {"sessionId": "sess-case-switch", "selectedModel": "model-a"},
        },
        {
            "id": "u-a1",
            "type": "session.usage_record",
            "timestamp": "2026-12-20T10:00:05Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u-a1"},
                    "model": "model-a",
                    "inputTokens": 20000,
                    "cacheReadTokens": 15000,
                    "cacheWriteTokens": 2000,
                    "outputTokens": 200,
                    "duration": 500,
                }
            },
        },
        {
            "type": "session.model_change",
            "timestamp": "2026-12-20T10:00:06Z",
            "data": {
                "previousModel": "model-a",
                "newModel": "model-b",
                "source": "user",
            },
        },
        # First call on previously unseen model-b re-writes warm prefix -> model_switch break
        {
            "id": "u-b1",
            "type": "session.usage_record",
            "timestamp": "2026-12-20T10:00:10Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u-b1"},
                    "model": "model-b",
                    "inputTokens": 20000,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 16000,
                    "outputTokens": 200,
                    "duration": 500,
                }
            },
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-12-20T10:00:11Z",
            "data": {"toolCallId": "tc-e1", "toolName": "edit", "arguments": {}},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-12-20T10:00:12Z",
            "data": {
                "toolCallId": "tc-e1",
                "success": True,
                "fileEdits": [
                    {"path": "/repo/Foo.py", "kind": "edit"},
                    {"path": "/repo/foo.py", "kind": "edit"},
                ],
            },
        },
    ]
    sdir = _write_session(tmp_path / "session-state", "sess-case-switch", events)
    doc = analyze_session(sdir, machine="host-a")
    assert doc["behavior"]["code_output"]["files_modified_count"] == 2
    cs = doc["behavior"]["cache_stability"]
    assert cs["cache_break_count"] == 1
    assert cs["breaks_by_reason"] == {"model_switch": 1}
    assert cs["breaks_by_model"] == {"model-b": 1}
    assert cs["estimated_wasted_cache_write_tokens"] == 16000
    assert doc["limits"]["behavior_capped"] is False
    assert doc["limits"]["complete"] is True

    # Verify outstanding-only schedule tracking + cap propagation to limits.behavior_capped
    monkeypatch.setattr(beh_mod, "_MAX_TRACKED_IDS", 2)
    t = "2026-12-20T11:00:0"
    cap_events: list[dict[str, Any]] = [
        {"type": "session.start", "timestamp": f"{t}0Z", "data": {"sessionId": "sess-cap"}},
        {"type": "session.schedule_created", "timestamp": f"{t}1Z", "data": {"id": 1}},
        {"type": "session.schedule_cancelled", "timestamp": f"{t}2Z", "data": {"id": 1}},
        {"type": "session.schedule_created", "timestamp": f"{t}3Z", "data": {"id": 2}},
        {"type": "session.schedule_cancelled", "timestamp": f"{t}4Z", "data": {"id": 2}},
        {"type": "session.schedule_created", "timestamp": f"{t}5Z", "data": {"id": 3}},
        {
            "type": "tool.execution_start",
            "timestamp": f"{t}6Z",
            "data": {"toolCallId": "tc-f", "toolName": "edit", "arguments": {}},
        },
        {
            "type": "tool.execution_complete",
            "timestamp": f"{t}7Z",
            "data": {
                "toolCallId": "tc-f",
                "success": True,
                "fileEdits": [
                    {"path": "/repo/a.py", "kind": "edit"},
                    {"path": "/repo/b.py", "kind": "edit"},
                    {"path": "/repo/c.py", "kind": "edit"},
                ],
            },
        },
    ]
    cap_dir = _write_session(tmp_path / "session-state", "sess-cap", cap_events)
    cap_doc = analyze_session(cap_dir, machine="host-a")
    assert cap_doc["behavior"]["dangling_obligations"]["uncancelled_schedule_count"] == 1
    assert cap_doc["limits"]["behavior_capped"] is True
    assert cap_doc["limits"]["complete"] is False
