"""Tests for programmatic session and daily fleet analytics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_logger import sessions
from agent_logger.__main__ import main as cli_main
from agent_logger.analytics import (
    SESSION_ANALYTICS_SCHEMA,
    analyze_session,
    classify_guidance_path,
    load_rate_card,
)
from agent_logger.analytics_daily import (
    DAILY_FLEET_SCHEMA,
    DAILY_MACHINE_SCHEMA,
    compile_daily_analytics,
)
from agent_logger.analytics_report import build_report, render_markdown_report
from agent_logger.config import load_config
from agent_logger.sync.analytics_hook import resolve_sync_analytics
from agent_logger.sync.engine import run_sync


def _write_jsonl(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def _make_session(
    state_root: Path,
    session_id: str,
    events: list[dict[str, Any]],
    *,
    workspace: dict[str, str] | None = None,
    origin: dict[str, Any] | None = None,
) -> Path:
    sdir = state_root / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(sdir / "events.jsonl", events)
    if workspace:
        lines = [f"{k}: {v}" for k, v in workspace.items()]
        (sdir / "workspace.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if origin:
        (sdir / "origin.json").write_text(json.dumps(origin), encoding="utf-8")
    return sdir


def _sample_rate_card(tmp_path: Path) -> Path:
    p = tmp_path / "rates.json"
    p.write_text(
        json.dumps(
            {
                "schema": "agent-logger.rate-card",
                "version": 1,
                "currency": "USD",
                "models": {
                    "model-alpha": {
                        "input_per_1m": 4.0,
                        "cache_read_per_1m": 0.4,
                        "cache_write_per_1m": 5.0,
                        "output_per_1m": 20.0,
                        "reasoning_included_in_output": True,
                    }
                },
                "aliases": {"model-alpha-preview": "model-alpha"},
            }
        ),
        encoding="utf-8",
    )
    return p


def _rich_events(
    session_id: str = "sess-rich-1",
    *,
    start_day: str = "2026-12-18",
    next_day: str = "2026-12-19",
    tool_tokens: int = 18000,
    avail_tools: int = 48,
    first_input: int = 60000,
) -> list[dict[str, Any]]:
    return [
        {
            "type": "session.start",
            "timestamp": f"{start_day}T23:50:00Z",
            "data": {
                "sessionId": session_id,
                "copilotVersion": "1.0.99",
                "startTime": f"{start_day}T23:50:00Z",
                "selectedModel": "model-alpha",
                "reasoningEffort": "high",
                "contextTier": "long_context",
                "context": {
                    "cwd": "/src/demo-repo.worktrees/calm-river-1111",
                    "gitRoot": "/src/demo-repo.worktrees/calm-river-1111",
                    "repository": "acme/demo-repo",
                    "branch": "worktree/calm-river-1111",
                },
            },
        },
        {
            "type": "instruction.update",
            "timestamp": f"{start_day}T23:50:01Z",
            "data": {
                "name": "sandbox-guidance",
                "authority": "runtime",
                "lifetime": "persistent",
                "content": "x" * 400,
            },
        },
        {
            "type": "user.message",
            "timestamp": f"{start_day}T23:50:05Z",
            "data": {"content": "Analyze the widget"},
        },
        {
            "type": "assistant.turn_start",
            "timestamp": f"{start_day}T23:50:06Z",
            "data": {"turnId": "0", "agentMode": "autopilot"},
        },
        # Call 1: inclusive inputTokens + tokenDetails (must NOT double-bill cached tokens)
        {
            "id": "evt-u1",
            "type": "session.usage_record",
            "timestamp": f"{start_day}T23:51:06Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u-1"},
                    "model": "model-alpha",
                    "inputTokens": first_input,
                    "cacheReadTokens": 40000,
                    "cacheWriteTokens": 5000,
                    "outputTokens": 1000,
                    "reasoningTokens": 200,
                    "duration": 60000,
                    "timeToFirstTokenMs": 1200.0,
                    "cost": 1.0,
                    "toolTokenCount": tool_tokens,
                    "availableToolCount": avail_tools,
                    "copilotUsage": {
                        "tokenDetails": [
                            {"tokenType": "input", "tokenCount": first_input - 45000},
                            {"tokenType": "cache_read", "tokenCount": 40000},
                            {"tokenType": "cache_write", "tokenCount": 5000},
                            {"tokenType": "output", "tokenCount": 1000},
                        ],
                        "totalNanoAiu": 20_000_000_000,
                    },
                }
            },
        },
        # Duplicate replay of u-1 (must be deduplicated)
        {
            "id": "evt-u1-dup",
            "type": "session.usage_record",
            "timestamp": f"{start_day}T23:51:06Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u-1"},
                    "model": "model-alpha",
                    "inputTokens": first_input,
                    "cacheReadTokens": 40000,
                    "cacheWriteTokens": 5000,
                    "outputTokens": 1000,
                    "duration": 60000,
                    "cost": 1.0,
                }
            },
        },
        {
            "type": "skill.invoked",
            "timestamp": f"{start_day}T23:51:10Z",
            "data": {
                "name": "code-review",
                "pluginName": "demo-plugin",
                "source": "plugin",
                "content": "y" * 2000,
            },
        },
        # Guidance file read
        {
            "type": "tool.execution_start",
            "timestamp": f"{start_day}T23:51:11Z",
            "data": {
                "toolCallId": "tc-1",
                "toolName": "view",
                "arguments": {"path": "/home/alice/demo-repo.worktrees/calm-river-1111/AGENTS.md"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": f"{start_day}T23:51:12Z",
            "data": {
                "toolCallId": "tc-1",
                "success": True,
                "result": {"content": "guidance text"},
                "toolTelemetry": {"metrics": {"result_token_count": 350}},
            },
        },
        # Non-guidance file read (should NOT appear in guidance_files_read)
        {
            "type": "tool.execution_start",
            "timestamp": f"{start_day}T23:51:13Z",
            "data": {
                "toolCallId": "tc-2",
                "toolName": "view",
                "arguments": {"path": "/home/alice/src/app.py"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": f"{start_day}T23:51:14Z",
            "data": {"toolCallId": "tc-2", "success": True, "result": {"content": "print(1)"}},
        },
        # 3 identical failing shell retries
        *[
            ev
            for idx in range(3)
            for ev in (
                {
                    "type": "tool.execution_start",
                    "timestamp": f"{start_day}T23:52:0{idx}Z",
                    "data": {
                        "toolCallId": f"tc-fail-{idx}",
                        "toolName": "bash",
                        "arguments": {"command": "pytest tests/broken.py"},
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "timestamp": f"{start_day}T23:52:0{idx + 1}Z",
                    "data": {
                        "toolCallId": f"tc-fail-{idx}",
                        "success": False,
                        "result": {"content": "Exit code 1: AssertionError in deadbeef1234"},
                    },
                },
            )
        ],
        # Subagent lifecycle
        {
            "type": "subagent.started",
            "timestamp": f"{start_day}T23:53:00Z",
            "data": {
                "toolCallId": "sub-1",
                "agentType": "explore",
                "model": "model-alpha",
            },
        },
        {
            "type": "subagent.completed",
            "timestamp": f"{start_day}T23:54:00Z",
            "data": {
                "toolCallId": "sub-1",
                "agentName": "explore",
                "totalTokens": 12000,
                "totalToolCalls": 5,
                "durationMs": 60000,
            },
        },
        {
            "type": "session.compaction_complete",
            "timestamp": f"{start_day}T23:55:00Z",
            "data": {
                "success": True,
                "tokensRemoved": 150000,
                "systemTokens": 24000,
                "toolDefinitionsTokens": 11000,
            },
        },
        {
            "type": "assistant.turn_end",
            "timestamp": f"{start_day}T23:56:06Z",
            "data": {"turnId": "0"},
        },
        # Next calendar day call with an unpriced model
        {
            "type": "assistant.turn_start",
            "timestamp": f"{next_day}T00:10:00Z",
            "data": {"turnId": "1", "agentMode": "autopilot"},
        },
        {
            "id": "evt-u2",
            "type": "session.usage_record",
            "timestamp": f"{next_day}T00:11:00Z",
            "data": {
                "usage": {
                    "accounting": {"usageId": "u-2"},
                    "model": "model-alpha-preview",
                    "inputTokens": 20000,
                    "cacheReadTokens": 10000,
                    "cacheWriteTokens": 0,
                    "outputTokens": 500,
                    "duration": 30000,
                    "cost": 0.5,
                    "toolTokenCount": tool_tokens,
                    "availableToolCount": avail_tools,
                }
            },
        },
        {
            "type": "session.task_complete",
            "timestamp": f"{next_day}T00:11:30Z",
            "data": {},
        },
        {
            "type": "assistant.turn_end",
            "timestamp": f"{next_day}T00:12:00Z",
            "data": {"turnId": "1"},
        },
    ]


def test_guidance_path_classification_strips_private_prefixes() -> None:
    assert classify_guidance_path("/Users/alice/repo.worktrees/abc-1/AGENTS.md") == "AGENTS.md"
    assert classify_guidance_path("/home/alice/AGENTS.md") == "AGENTS.md"
    assert classify_guidance_path(r"C:\Users\bob\AGENTS.md") == "AGENTS.md"
    assert (
        classify_guidance_path(
            r"C:\Users\bob\.copilot\installed-plugins\suite\my-plugin\skills\foo\SKILL.md"
        )
        == "my-plugin/skills/foo/SKILL.md"
    )
    assert classify_guidance_path("/repo/docs/guide.md") == "docs/guide.md"
    assert classify_guidance_path("/repo/.ai/rules/policy.mdc") == ".ai/rules/policy.mdc"
    assert classify_guidance_path("/repo/src/main.py") is None


def test_analyze_session_token_math_rate_card_and_multiday_split(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    sdir = _make_session(
        state,
        "sess-rich-1",
        _rich_events("sess-rich-1"),
        workspace={"id": "sess-rich-1", "summary": "Test rich session"},
    )
    rate_card = load_rate_card(_sample_rate_card(tmp_path))

    doc = analyze_session(sdir, machine="host-a", rate_card=rate_card, tz_name="UTC")
    assert doc["schema"] == SESSION_ANALYTICS_SCHEMA
    assert doc["accounting_source"] == "transcript-usage-record"
    assert doc["worktree_id"] == "calm-river-1111"
    assert doc["repository"] == "acme/demo-repo"

    # Deduplication + non-double-counted cached input math:
    # Call 1 (model-alpha): 15k uncached + 40k cache_read + 5k cache_write + 1k output
    #   cost = 0.015*4 + 0.04*0.4 + 0.005*5 + 0.001*20 = 0.06 + 0.016 + 0.025 + 0.02 = 0.121
    m_alpha = doc["usage"]["by_model"]["model-alpha"]
    assert m_alpha["calls"] == 1
    assert m_alpha["uncached_input_tokens"] == 15000
    assert m_alpha["cache_read_tokens"] == 40000
    assert m_alpha["cache_write_tokens"] == 5000
    assert m_alpha["output_tokens"] == 1000
    assert m_alpha["cost_usd"] == pytest.approx(0.121, abs=1e-6)
    assert m_alpha["usd_per_api_minute"] == pytest.approx(0.121, abs=1e-6)

    # Alias resolution on Call 2 (model-alpha-preview -> model-alpha):
    # 10k uncached + 10k cache_read + 500 output -> 0.04 + 0.004 + 0.01 = 0.054
    m_prev = doc["usage"]["by_model"]["model-alpha-preview"]
    assert m_prev["cost_usd"] == pytest.approx(0.054, abs=1e-6)
    assert doc["usage"]["totals"]["cost_source"] == "rate-card-complete"
    assert doc["usage"]["totals"]["cost_usd"] == pytest.approx(0.175, abs=1e-6)

    # Multi-day split
    assert sorted(doc["by_day"].keys()) == ["2026-12-18", "2026-12-19"]
    assert doc["by_day"]["2026-12-18"]["totals"]["calls"] == 1
    assert doc["by_day"]["2026-12-19"]["totals"]["calls"] == 1

    # Guidance footprint & ingestion
    g = doc["guidance"]
    assert g["first_turn_input_tokens"] == 60000
    assert g["tool_token_count"]["median"] == 18000
    assert g["compaction_system_tokens_median"] == 24000
    assert g["compaction_tool_def_tokens_median"] == 11000
    assert g["skills_invoked"][0]["skill"] == "code-review"
    assert g["skills_invoked"][0]["est_tokens"] == 500
    assert [x["path"] for x in g["guidance_files_read"]] == ["AGENTS.md"]
    assert g["guidance_files_read"][0]["est_tokens"] == 350

    # Tools, retries, subagents, health
    assert doc["tools"]["by_tool"]["bash"]["failures"] == 3
    assert doc["tools"]["by_tool"]["bash"]["max_consecutive_failures"] == 3
    assert doc["health"]["max_identical_tool_retry_streak"] == 3
    assert doc["health"]["compactions"] == 1
    assert doc["health"]["unfinished_autopilot"] is False
    assert doc["subagents"]["completed"] == 1
    assert doc["subagents"]["total_tokens"] == 12000


def test_unpriced_models_stay_none_never_zero(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    sdir = _make_session(state, "sess-unpriced", _rich_events("sess-unpriced"))
    doc = analyze_session(sdir, machine="host-a", rate_card=None)
    assert doc["usage"]["totals"]["cost_usd"] is None
    assert doc["usage"]["totals"]["cost_source"] == "unpriced"
    assert doc["usage"]["by_model"]["model-alpha"]["cost_usd"] is None


def test_archive_and_shutdown_fallback_support(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    archive_store = tmp_path / "archived"
    events = [
        {
            "type": "session.start",
            "timestamp": "2026-12-10T10:00:00Z",
            "data": {"sessionId": "sess-old-1", "context": {"repository": "acme/legacy"}},
        },
        {
            "type": "session.shutdown",
            "timestamp": "2026-12-10T10:30:00Z",
            "data": {
                "accountingSnapshot": {
                    "totalApiDurationMs": 120000,
                    "modelMetrics": {
                        "model-alpha": {
                            "requests": {"count": 4, "cost": 2.0},
                            "usage": {
                                "inputTokens": 50000,
                                "cacheReadTokens": 30000,
                                "cacheWriteTokens": 0,
                                "outputTokens": 2000,
                                "reasoningTokens": 0,
                            },
                            "tokenDetails": {"input": {"tokenCount": 20000}},
                            "totalNanoAiu": 15_000_000_000,
                        }
                    },
                }
            },
        },
    ]
    sdir = _make_session(state, "sess-old-1", events)
    ref = sessions.archive_session(sdir, archive_store)

    doc = analyze_session(ref, machine="host-cold")
    assert doc["source_kind"] == "archive"
    assert doc["accounting_source"] == "shutdown-snapshot"
    assert doc["usage"]["by_model"]["model-alpha"]["uncached_input_tokens"] == 20000
    assert doc["usage"]["by_model"]["model-alpha"]["cache_read_tokens"] == 30000
    assert doc["usage"]["totals"]["calls"] == 4


def test_daily_corpus_compilation_cache_reprice_and_compare_cutoff(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    # Before cutoff (high guidance footprint) on host-a
    _make_session(
        corpus / "host-a" / "session-state",
        "sess-before",
        _rich_events(
            "sess-before",
            start_day="2026-12-17",
            next_day="2026-12-18",
            tool_tokens=22000,
            avail_tools=60,
            first_input=80000,
        ),
    )
    # After cutoff (trimmed guidance footprint) on host-b
    _make_session(
        corpus / "host-b" / "session-state",
        "sess-after",
        _rich_events(
            "sess-after",
            start_day="2026-12-19",
            next_day="2026-12-20",
            tool_tokens=9000,
            avail_tools=24,
            first_input=48000,
        ),
    )

    out_dir = tmp_path / "analytics"
    res1 = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus)
    assert res1["sources_scanned"] == 2
    assert res1["sessions_scanned"] == 2
    assert res1["cache_misses"] == 2
    assert res1["cache_hits"] == 0
    assert set(res1["days_written"]) == {"2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"}

    # Verify daily files and schemas
    day_machine = json.loads((out_dir / "daily" / "2026-12-17" / "host-a.json").read_text())
    day_fleet = json.loads((out_dir / "daily" / "2026-12-17" / "fleet.json").read_text())
    assert day_machine["schema"] == DAILY_MACHINE_SCHEMA
    assert day_fleet["schema"] == DAILY_FLEET_SCHEMA
    assert day_fleet["totals"]["cost_usd"] is None

    # Second run hits incremental fingerprint cache and writes zero files
    res2 = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus)
    assert res2["cache_hits"] == 2
    assert res2["cache_misses"] == 0
    assert res2["files_written"] == 0

    # Report re-prices on the fly + computes before-vs-after guidance deltas
    rc = load_rate_card(_sample_rate_card(tmp_path))
    report = build_report(
        out_dir,
        compare_cutoff="2026-12-19T00:00:00Z",
        rate_card=rc,
    )
    assert report["totals"]["cost_usd"] is not None
    assert report["totals"]["cost_usd"] > 0
    comp = report["comparison"]
    assert comp is not None
    assert comp["before"]["sessions"] == 1
    assert comp["after"]["sessions"] == 1
    assert comp["before"]["median_first_turn_input_tokens"] == 80000.0
    assert comp["after"]["median_first_turn_input_tokens"] == 48000.0
    assert comp["deltas_pct"]["median_first_turn_input_tokens"] == pytest.approx(-40.0)
    assert comp["deltas_pct"]["median_tool_token_count"] < -50.0

    md = render_markdown_report(report)
    assert "Model Spend & Burn Rate" in md
    assert "Before-vs-After Impact" in md
    assert "-40.0%" in md


def test_cli_analytics_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "copilot" / "session-state"
    sdir = _make_session(state, "sess-cli-1", _rich_events("sess-cli-1"))
    rates = _sample_rate_card(tmp_path)
    out_dir = tmp_path / "out"

    assert cli_main(["analytics", "session", str(sdir), "--rate-card", str(rates)]) == 0
    sess_payload = json.loads(capsys.readouterr().out)
    assert sess_payload["session_id"] == "sess-cli-1"
    assert sess_payload["usage"]["totals"]["cost_usd"] == pytest.approx(0.175, abs=1e-6)

    assert (
        cli_main(
            [
                "analytics",
                "daily",
                "--state-root",
                str(state),
                "--machine",
                "devbox-1",
                "--out",
                str(out_dir),
            ]
        )
        == 0
    )
    daily_payload = json.loads(capsys.readouterr().out)
    assert daily_payload["sessions_included"] == 1

    assert (
        cli_main(
            [
                "analytics",
                "report",
                "--analytics-dir",
                str(out_dir),
                "--rate-card",
                str(rates),
                "--format",
                "markdown",
            ]
        )
        == 0
    )
    md_out = capsys.readouterr().out
    assert "# Agent Logger Fleet Usage & Guidance Analytics Report" in md_out
    assert "`model-alpha`" in md_out


def test_sync_analytics_opt_in_hook(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    src = tmp_path / "copilot"
    _make_session(src / "session-state", "sess-sync-1", _rich_events("sess-sync-1"))
    dest = tmp_path / "synced-sessions"
    analytics_out = tmp_path / "synced-analytics"

    (home / "config.yaml").write_text(
        "\n".join(
            [
                "schema_version: 1",
                "machine:",
                "  name: sync-host",
                "sync:",
                "  target: local",
                f"  source: {json.dumps(str(src))}",
                "  usage_capture: false",
                "  analytics:",
                "    enabled: true",
                f"    out: {json.dumps(str(analytics_out))}",
                "  targets:",
                "    local:",
                f"      path: {json.dumps(str(dest))}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = load_config(home=home, include_repo=False)
    assert resolve_sync_analytics(cfg.as_dict())["enabled"] is True
    assert run_sync(cfg) == 0
    assert (analytics_out / "daily" / "2026-12-18" / "sync-host.json").is_file()
    assert (analytics_out / "rollups" / "sessions-index.json").is_file()


def test_review_regressions_reordered_json_mixed_usage_summaries_currency_and_midnight(
    tmp_path: Path,
) -> None:
    state = tmp_path / "session-state"
    # 1. Reordered JSON with nested "type" + >300-char payload before top-level type
    # 2. assistant.usage BEFORE session.usage_record (must NOT double count)
    # 3. Turn crossing midnight (23:55 -> 00:05) splits 5m / 5m across days
    # 4. Workspace summary omitted by default (content-free)
    sdir = state / "sess-reg-1"
    sdir.mkdir(parents=True)
    (sdir / "workspace.yaml").write_text(
        "id: sess-reg-1\nsummary: secret token ghp_1234567890abcdef1234567890abcdef1234\n",
        encoding="utf-8",
    )
    reordered_line = (
        '{"data":{"nested":{"type":"text","pad":"'
        + ("a" * 400)
        + '"},"usage":{"accounting":{"usageId":"u-primary"},"model":"model-alpha",'
        '"inputTokens":10000,"cacheReadTokens":0,"cacheWriteTokens":0,"outputTokens":200,'
        '"duration":60000}},"timestamp":"2026-12-18T23:56:00Z","type":"session.usage_record"}'
    )
    raw_lines = [
        json.dumps(
            {
                "type": "session.start",
                "timestamp": "2026-12-18T23:54:00Z",
                "data": {"sessionId": "sess-reg-1"},
            }
        ),
        json.dumps(
            {
                "type": "assistant.turn_start",
                "timestamp": "2026-12-18T23:55:00Z",
                "data": {"turnId": "t0"},
            }
        ),
        json.dumps(
            {
                "id": "fb-1",
                "type": "assistant.usage",
                "timestamp": "2026-12-18T23:55:30Z",
                "data": {"model": "model-alpha", "inputTokens": 99999, "outputTokens": 999},
            }
        ),
        reordered_line,
        json.dumps(
            {
                "type": "assistant.turn_end",
                "timestamp": "2026-12-19T00:05:00Z",
                "data": {"turnId": "t0"},
            }
        ),
    ]
    (sdir / "events.jsonl").write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    doc = analyze_session(sdir, machine="host-a")
    assert doc["summary"] is None
    assert doc["accounting_source"] == "transcript-usage-record"
    assert doc["usage"]["totals"]["calls"] == 1
    assert doc["usage"]["totals"]["uncached_input_tokens"] == 10000
    assert doc["by_day"]["2026-12-18"]["active_duration_ms"] == pytest.approx(300_000.0)
    assert doc["by_day"]["2026-12-19"]["active_duration_ms"] == pytest.approx(300_000.0)

    # Non-USD rate card rejected
    eur_card = tmp_path / "eur.json"
    eur_card.write_text(
        json.dumps(
            {"schema": "agent-logger.rate-card", "version": 1, "currency": "EUR", "models": {}}
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="only 'USD'"):
        load_rate_card(eur_card)


def test_review_regressions_multimachine_window_guidance_pricing_and_evidence_cache(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    out_dir = tmp_path / "analytics"
    rc = load_rate_card(_sample_rate_card(tmp_path))

    # Multi-day session on host-a (skill invoked ONLY on 2026-12-18)
    _make_session(
        corpus / "host-a" / "session-state",
        "sess-a",
        _rich_events("sess-a", start_day="2026-12-18", next_day="2026-12-19"),
    )
    # Single-day session on host-b with initially empty usage (evidence added later)
    s_b = _make_session(
        corpus / "host-b" / "session-state",
        "sess-b",
        [
            {
                "type": "session.start",
                "timestamp": "2026-12-19T10:00:00Z",
                "data": {"sessionId": "sess-b"},
            },
            {
                "type": "assistant.turn_start",
                "timestamp": "2026-12-19T10:00:01Z",
                "data": {"turnId": "0"},
            },
            {
                "type": "assistant.turn_end",
                "timestamp": "2026-12-19T10:01:01Z",
                "data": {"turnId": "0"},
            },
        ],
    )

    # Compile host-a with rate card, then host-b into SAME shared out_dir
    compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-a", rate_card=rc)
    compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-b", rate_card=rc)

    # Shared index & fleet.json retain BOTH host-a and host-b
    idx = json.loads((out_dir / "rollups" / "sessions-index.json").read_text())
    assert {s["machine"] for s in idx["sessions"]} == {"host-a", "host-b"}
    fleet_19 = json.loads((out_dir / "daily" / "2026-12-19" / "fleet.json").read_text())
    assert set(fleet_19["by_machine"].keys()) == {"host-a", "host-b"}

    # Day-scoped guidance: skill invoked on Dec 18 does NOT appear on Dec 19
    day18_a = json.loads((out_dir / "daily" / "2026-12-18" / "host-a.json").read_text())
    day19_a = json.loads((out_dir / "daily" / "2026-12-19" / "host-a.json").read_text())
    assert len(day18_a["guidance"]["top_skills"]) == 1
    assert day19_a["guidance"]["top_skills"] == []

    # Report without --rate-card preserves compiled costs AND slices by --since/--until
    rep_19 = build_report(out_dir, since="2026-12-19", until="2026-12-19")
    assert rep_19["totals"]["calls"] == 1
    assert rep_19["totals"]["cost_usd"] == pytest.approx(0.054, abs=1e-6)

    # Adding usage-evidence.json invalidates the fingerprint cache for sess-b
    (s_b / "usage-evidence.json").write_text(
        json.dumps(
            {
                "schema": "agent-logger.usage-evidence",
                "version": 1,
                "session_id": "sess-b",
                "records": [
                    {
                        "source": "session-store",
                        "values": {
                            "created_at": "2026-12-19T10:05:00Z",
                            "model": "model-alpha",
                            "input_tokens": 5000,
                            "output_tokens": 100,
                            "duration_ms": 10000,
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res_ev = compile_daily_analytics(
        out_dir=out_dir, corpus_root=corpus, machine="host-b", rate_card=rc
    )
    assert res_ev["cache_misses"] == 1
    assert res_ev["files_written"] > 0


def test_sync_analytics_respects_allowlist_and_resolves_target_root_with_archive(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    src = tmp_path / "copilot"
    _make_session(
        src / "session-state",
        "sess-allowed",
        _rich_events("sess-allowed"),
        workspace={"id": "sess-allowed", "cwd": "/src/allowed-repo"},
    )
    _make_session(
        src / "session-state",
        "sess-denied",
        _rich_events("sess-denied"),
        workspace={"id": "sess-denied", "cwd": "/src/private-repo"},
    )
    dest = tmp_path / "hub" / "sessions"
    # Pre-place an allowed hub-only archive AND a stale disallowed hub-only archive
    hub_tmp = tmp_path / "hub-tmp"
    hub_sdir = _make_session(
        hub_tmp,
        "sess-hub-arc",
        _rich_events("sess-hub-arc", start_day="2026-12-15", next_day="2026-12-16"),
        workspace={"id": "sess-hub-arc", "cwd": "/src/allowed-repo"},
    )
    sessions.archive_session(hub_sdir, dest / "sync-host" / "archived")
    hub_denied = _make_session(
        hub_tmp,
        "sess-hub-denied",
        _rich_events("sess-hub-denied", start_day="2026-12-15", next_day="2026-12-16"),
        workspace={"id": "sess-hub-denied", "cwd": "/src/private-repo"},
    )
    sessions.archive_session(hub_denied, dest / "sync-host" / "archived")

    (home / "config.yaml").write_text(
        "\n".join(
            [
                "schema_version: 1",
                "machine:",
                "  name: sync-host",
                "sync:",
                "  target: local",
                f"  source: {json.dumps(str(src))}",
                "  repo_allowlist: [allowed-repo]",
                "  repo_allowlist_fail_closed: true",
                "  usage_capture: false",
                "  analytics:",
                "    enabled: true",
                "  targets:",
                "    local:",
                f"      path: {json.dumps(str(dest))}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = load_config(home=home, include_repo=False)
    assert run_sync(cfg) == 0
    # Default sibling analytics/ next to dest (NOT under home!)
    implicit_out = tmp_path / "hub" / "analytics"
    idx = json.loads((implicit_out / "rollups" / "sessions-index.json").read_text())
    found_ids = {s["session_id"] for s in idx["sessions"]}
    assert "sess-allowed" in found_ids
    assert "sess-hub-arc" in found_ids
    assert "sess-denied" not in found_ids
    assert "sess-hub-denied" not in found_ids

    # Raw-source fallback with explicit include_session_ids also excludes sess-denied
    raw_out = tmp_path / "raw-out"
    compile_daily_analytics(
        out_dir=raw_out,
        state_root=src / "session-state",
        machine="sync-host",
        include_session_ids={"sess-allowed"},
    )
    raw_idx = json.loads((raw_out / "rollups" / "sessions-index.json").read_text())
    assert {s["session_id"] for s in raw_idx["sessions"]} == {"sess-allowed"}


def test_review_regressions_round2_categories_streaks_parse_errors_and_reconciliation(
    tmp_path: Path,
) -> None:
    # 1. Five identical SUCCESSFUL tool calls do NOT mark likely_stuck;
    #    error signatures use content-free categories; partial tail marks incomplete.
    sdir = tmp_path / "session-state" / "sess-r2"
    sdir.mkdir(parents=True)
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "timestamp": "2026-12-18T10:00:00Z",
            "data": {"sessionId": "sess-r2"},
        }
    ]
    for i in range(5):
        events.append({
            "type": "tool.execution_start",
            "timestamp": f"2026-12-18T10:00:0{i}Z",
            "data": {
                "toolCallId": f"ok-{i}",
                "toolName": "view",
                "arguments": {"path": "/repo/src/a.py"},
            },
        })
        events.append({
            "type": "tool.execution_complete",
            "timestamp": f"2026-12-18T10:00:0{i + 1}Z",
            "data": {"toolCallId": f"ok-{i}", "success": True, "result": {"content": "ok"}},
        })
    events.append({
        "type": "tool.execution_start",
        "timestamp": "2026-12-18T10:01:00Z",
        "data": {"toolCallId": "err-1", "toolName": "bash", "arguments": {"command": "pytest"}},
    })
    events.append({
        "type": "tool.execution_complete",
        "timestamp": "2026-12-18T10:01:01Z",
        "data": {
            "toolCallId": "err-1",
            "success": False,
            "result": {"content": "AssertionError in /home/alice/secret/file.py"},
        },
    })
    raw = "\n".join(json.dumps(e) for e in events) + '\n{"type":"session.usage_record","partial'
    (sdir / "events.jsonl").write_text(raw, encoding="utf-8")

    doc = analyze_session(sdir, machine="host-a")
    assert doc["health"]["max_identical_tool_retry_streak"] == 1
    assert doc["health"]["likely_stuck"] is False
    assert doc["limits"]["parse_errors"] >= 1
    assert doc["limits"]["complete"] is False
    top_err = doc["tools"]["by_tool"]["bash"]["top_errors"][0]["signature"]
    assert top_err == "assertion-or-test"
    assert "alice" not in top_err and "secret" not in top_err

    # 2. Missing daily file triggers rebuild; removed session prunes obsolete daily files;
    #    mixed priced + unpriced sessions preserve partial spend.
    corpus = tmp_path / "corpus"
    out_dir = tmp_path / "analytics"
    rc = load_rate_card(_sample_rate_card(tmp_path))
    _make_session(
        corpus / "host-a" / "session-state",
        "sess-priced",
        _rich_events("sess-priced", start_day="2026-12-18", next_day="2026-12-19"),
    )
    _make_session(
        corpus / "host-b" / "session-state",
        "sess-unpriced",
        _rich_events("sess-unpriced", start_day="2026-12-18", next_day="2026-12-19"),
    )
    compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-a", rate_card=rc)
    compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-b", rate_card=None)

    # Partial preserved pricing retains host-a's known spend instead of dropping to None
    rep = build_report(out_dir)
    assert rep["totals"]["cost_usd"] == pytest.approx(0.175, abs=1e-6)
    assert rep["totals"]["cost_source"] == "preserved-partial"

    # Deleting a daily file forces restoration on next compile
    day18_fleet = out_dir / "daily" / "2026-12-18" / "fleet.json"
    day18_fleet.unlink()
    res_restore = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, rate_card=rc)
    assert res_restore["files_written"] > 0
    assert day18_fleet.is_file()

    # Removing all host-b sessions prunes obsolete daily/2026-12-18/host-b.json
    import shutil

    shutil.rmtree(corpus / "host-b" / "session-state" / "sess-unpriced")
    compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, rate_card=rc)
    assert not (out_dir / "daily" / "2026-12-18" / "host-b.json").exists()


