"""Tests for session-outcomes ingestion and tiered analytics evaluation pipeline."""

from __future__ import annotations

import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_eval_cohort import (
    build_eval_packets,
    classify_anomalies,
    select_eval_cohort,
)
from agent_logger.analytics_eval_rubric import (
    DEFAULT_STAGE1_COMMAND,
    extract_json_object,
    invoke_headless_command,
    run_stage1_eval,
    validate_rubric_result,
)
from agent_logger.analytics_eval_synthesis import (
    build_stage2_bundle,
    run_stage2_synthesis,
    validate_synthesis_findings,
)
from agent_logger.analytics_outcomes import (
    SESSION_OUTCOMES_SCHEMA,
    aggregate_outcomes,
    load_session_outcomes,
    resolve_session_outcome,
)
from agent_logger.analytics_pricing import load_rate_card
from agent_logger.analytics_report import build_report, render_markdown_report


def _make_events(
    sid: str,
    *,
    model: str,
    started_at: str,
    turns: int = 3,
    with_switch: bool = False,
    with_refusal: bool = False,
    with_ask_user: bool = False,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "timestamp": started_at,
            "data": {
                "sessionId": sid,
                "selectedModel": model,
                "context": {"cwd": "/repo/app", "branch": "feat/test", "repository": "org/app"},
            },
        }
    ]
    for idx in range(1, turns + 1):
        ts = started_at.replace("00:00Z", f"0{idx}:00Z")
        events.append({
            "type": "user.message",
            "timestamp": ts,
            "data": {"content": f"Turn {idx} prompt for {sid}", "source": "human"},
        })
        events.append({
            "type": "assistant.turn_start",
            "timestamp": ts,
            "data": {"turnId": str(idx)},
        })
        if with_switch and idx == 2:
            events.append({
                "type": "session.model_change",
                "timestamp": ts,
                "data": {"previousModel": model, "newModel": "model-b", "source": "user"},
            })
        if with_ask_user and idx == 2:
            events.append({
                "type": "tool.execution_start",
                "timestamp": ts,
                "data": {"toolCallId": f"ask-{idx}", "toolName": "ask_user", "arguments": {}},
            })
            events.append({
                "type": "tool.execution_complete",
                "timestamp": ts,
                "data": {"toolCallId": f"ask-{idx}", "toolName": "ask_user", "success": True},
            })
        content = (
            "I cannot comply with that request."
            if (with_refusal and idx == 2)
            else f"Done turn {idx}."
        )
        events.append({
            "type": "assistant.message",
            "timestamp": ts,
            "data": {"content": content},
        })
        events.append({
            "type": "assistant.usage",
            "timestamp": ts,
            "data": {
                "model": model,
                "inputTokens": 20_000,
                "outputTokens": 1_000,
                "cacheReadTokens": 10_000,
                "cacheWriteTokens": 2_000,
                "duration": 1500,
            },
        })
        events.append({
            "type": "assistant.turn_end",
            "timestamp": ts,
            "data": {"turnId": str(idx)},
        })
    return events


def _write_live_session(root: Path, sid: str, events: list[dict[str, Any]]) -> Path:
    sdir = root / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    (sdir / "workspace.yaml").write_text(
        f"id: {sid}\ncwd: /repo/app\nbranch: feat/test\nrepository: org/app\n",
        encoding="utf-8",
    )
    return sdir


def _write_wrapped_zip_session(archived_dir: Path, sid: str, events: list[dict[str, Any]]) -> Path:
    archived_dir.mkdir(parents=True, exist_ok=True)
    zpath = archived_dir / f"{sid}.zip"
    payload = "\n".join(json.dumps(e) for e in events) + "\n"
    ws = f"id: {sid}\ncwd: /repo/app\nbranch: feat/test\nrepository: org/app\n"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{sid}/events.jsonl", payload)
        zf.writestr(f"{sid}/workspace.yaml", ws)
    return zpath


def _write_targz_session(
    archived_dir: Path, sid: str, events: list[dict[str, Any]]
) -> Path:
    archived_dir.mkdir(parents=True, exist_ok=True)
    tpath = archived_dir / f"{sid}.tar.gz"
    payload = ("\n".join(json.dumps(e) for e in events) + "\n").encode()
    ws = f"id: {sid}\ncwd: /repo/app\nbranch: feat/test\nrepository: org/app\n".encode()
    with tarfile.open(tpath, "w:gz") as tf:
        for name, raw in (("events.jsonl", payload), ("workspace.yaml", ws)):
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return tpath


def _make_rate_card(path: Path) -> Path:
    card = {
        "schema": "agent-logger.rate-card",
        "version": 1,
        "currency": "USD",
        "models": {
            "model-a": {
                "input_per_1m": 3.0,
                "cache_read_per_1m": 0.3,
                "cache_write_per_1m": 3.75,
                "output_per_1m": 15.0,
            },
            "model-b": {
                "input_per_1m": 5.0,
                "cache_read_per_1m": 0.5,
                "cache_write_per_1m": 6.25,
                "output_per_1m": 25.0,
            },
        },
    }
    path.write_text(json.dumps(card), encoding="utf-8")
    return path


def _valid_rubric_json(
    *,
    outcome: str = "achieved",
    efficiency: str = "efficient",
    complexity: int = 3,
    stuck: str = "none",
    refusal: str = "none",
) -> str:
    return json.dumps({
        "task_class": "feature",
        "complexity": complexity,
        "outcome": outcome,
        "efficiency_verdict": efficiency,
        "primary_waste_driver": "" if efficiency == "efficient" else "redundant_reads",
        "stuck_loop": {"type": stuck, "turns": [2] if stuck != "none" else [], "note": "checked"},
        "refusal_or_overcaution": {
            "type": refusal,
            "turns": [2] if refusal != "none" else [],
            "note": "checked",
        },
        "model_pitfalls": [{"tag": "over_reading", "note": "read twice", "turns": [1]}],
        "tool_struggle_root_causes": [
            {"tool": "shell", "root_cause": "quoting", "note": "escaped quote error"}
        ],
        "operator_prompt_gaps": [
            {
                "tag": "missing_acceptance_criteria",
                "suggestion": "Specify expected CLI exit code and output path.",
            }
        ],
        "dangling_loose_ends": ["forgot to run mypy"] if outcome != "achieved" else [],
    })


def test_outcomes_loading_validation_and_report_integration(tmp_path: Path) -> None:
    corpus = tmp_path / "sessions"
    host_live = corpus / "host-a" / "session-state"
    _write_live_session(
        host_live,
        "sess-1",
        _make_events("sess-1", model="model-a", started_at="2026-12-17T10:00:00Z"),
    )
    _write_live_session(
        host_live,
        "sess-2",
        _make_events("sess-2", model="model-b", started_at="2026-12-20T10:00:00Z"),
    )

    rc_path = _make_rate_card(tmp_path / "rates.json")
    rc = load_rate_card(rc_path)
    analytics_dir = tmp_path / "analytics"
    compile_daily_analytics(out_dir=analytics_dir, corpus_root=corpus, rate_card=rc)

    outcomes_path = tmp_path / "outcomes.json"
    outcomes_path.write_text(
        json.dumps({
            "schema": SESSION_OUTCOMES_SCHEMA,
            "version": 1,
            "records": [
                {
                    "session_id": "sess-1",
                    "worktree_id": "wt-1",
                    "era": "pre_overhaul",
                    "pull_requests": [
                        {"ref": "org/app#42", "provider": "github", "state": "completed"}
                    ],
                    "worktree": {"finalized": True, "unsettled_claims": 0, "abandoned": False},
                    "dispatch_task": {
                        "terminal_state": "completed",
                        "claim_retries": 0,
                        "steer_count": 1,
                    },
                }
            ],
        }),
        encoding="utf-8",
    )

    idx = load_session_outcomes(outcomes_path)
    unmatched = resolve_session_outcome({"session_id": "sess-2"}, idx)
    assert unmatched["outcome_status"] == "unlinked"
    assert unmatched["pull_requests"] == []

    report = build_report(
        analytics_dir,
        outcomes_index=idx,
        rate_card=rc,
        eval_summary={
            "aggregates": {
                "evaluated_sessions": 2,
                "overall": {
                    "achieved_rate": 0.5,
                    "efficient_rate": 0.5,
                    "stuck_rate": 0.0,
                    "refusal_or_overcaution_rate": 0.5,
                },
            },
            "synthesis_findings": {"executive_verdict": "Guidance trimming lowered spend."},
        },
    )
    out = report["outcomes"]
    assert out["total_sessions"] == 2
    assert out["linked_sessions"] == 1
    assert out["unlinked_sessions"] == 1
    assert out["unique_prs_merged"] == 1
    assert out["pr_merge_rate"] == 1.0
    assert out["usd_per_merged_pr"] is not None and out["usd_per_merged_pr"] > 0
    assert out["worktree_finalize_rate"] == 1.0

    md = render_markdown_report(report)
    assert "## External Outcomes (Joined)" in md
    assert "## Tiered Evaluation Summary" in md
    assert "Guidance trimming lowered spend." in md

    # Invalid schema raises ValueError
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(
        json.dumps({"schema": "wrong", "version": 1, "records": []}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="unsupported outcomes schema"):
        load_session_outcomes(bad_path)

    # JSONL support
    jsonl_path = tmp_path / "outcomes.jsonl"
    jsonl_line = json.dumps(
        {"session_id": "sess-2", "worktree": {"finalized": False, "abandoned": True}}
    )
    jsonl_path.write_text(jsonl_line + "\n", encoding="utf-8")
    idx_jsonl = load_session_outcomes(jsonl_path)
    agg = aggregate_outcomes([{"session_id": "sess-2", "usage": {"by_model": {}}}], idx_jsonl)
    assert agg["worktrees_abandoned"] == 1


def test_end_to_end_stage0_stage1_stage2_pipeline(tmp_path: Path) -> None:
    corpus = tmp_path / "sessions"
    live_root = corpus / "host-a" / "session-state"
    arc_root = corpus / "host-a" / "archived"

    # Build 6 sessions across 2 models, pre/post cutoff, live + tar.gz + wrapped zip
    _write_live_session(
        live_root,
        "s-pre-a-1",
        _make_events("s-pre-a-1", model="model-a", started_at="2026-12-17T08:00:00Z"),
    )
    _write_live_session(
        live_root,
        "s-pre-a-anom",
        _make_events(
            "s-pre-a-anom",
            model="model-a",
            started_at="2026-12-17T09:00:00Z",
            with_switch=True,
            with_refusal=True,
        ),
    )
    _write_targz_session(
        arc_root,
        "s-pre-b-1",
        _make_events("s-pre-b-1", model="model-b", started_at="2026-12-17T11:00:00Z"),
    )
    _write_wrapped_zip_session(
        arc_root,
        "s-post-a-1",
        _make_events("s-post-a-1", model="model-a", started_at="2026-12-20T08:00:00Z"),
    )
    _write_live_session(
        live_root,
        "s-post-b-1",
        _make_events("s-post-b-1", model="model-b", started_at="2026-12-20T09:00:00Z"),
    )
    _write_live_session(
        live_root,
        "s-post-b-anom",
        _make_events(
            "s-post-b-anom",
            model="model-b",
            started_at="2026-12-20T10:00:00Z",
            with_ask_user=True,
        ),
    )

    rc = load_rate_card(_make_rate_card(tmp_path / "rates.json"))
    analytics_dir = tmp_path / "analytics"
    compile_daily_analytics(out_dir=analytics_dir, corpus_root=corpus, rate_card=rc)

    # Stage 0a: Cohort selection (deterministic & balanced)
    cohort1 = select_eval_cohort(
        analytics_dir,
        target_size=6,
        anomaly_share=0.5,
        compare_cutoff="2026-12-19T00:00:00Z",
        rate_card=rc,
        seed=7,
    )
    cohort2 = select_eval_cohort(
        analytics_dir,
        target_size=6,
        anomaly_share=0.5,
        compare_cutoff="2026-12-19T00:00:00Z",
        rate_card=rc,
        seed=7,
    )
    assert cohort1 == cohort2
    assert cohort1["selected_count"] == 6
    assert cohort1["role_counts"]["anomaly"] >= 1
    assert set(cohort1["model_counts"].keys()) == {"model-a", "model-b"}

    # Stage 0b: Packet building across live, .tar.gz, and wrapped .zip
    eval_dir = tmp_path / "eval"
    manifest = build_eval_packets(
        cohort1,
        analytics_dir=analytics_dir,
        out_dir=eval_dir,
        corpus_root=corpus,
        rate_card=rc,
        max_packet_chars=16_000,
    )
    assert manifest["built_count"] == 6
    assert manifest["skipped_count"] == 0
    for entry in manifest["packets"]:
        pkt = json.loads((eval_dir / entry["packet_file"]).read_text(encoding="utf-8"))
        assert pkt["packet_sha256"] == entry["packet_sha256"]
        assert pkt["transcript_markdown"]
        assert pkt["analytics_summary"]["behavior"] is not None

    # Stage 1: dry-run invokes zero calls
    s1_dry = run_stage1_eval(
        eval_dir, out_dir=eval_dir, judge_model="fast-judge-1", dry_run=True
    )
    assert s1_dry["dry_run"] is True
    assert s1_dry["pending_evaluations"] == 6

    # Stage 1: live run with retry on invalid JSON + caching on rerun
    calls: list[str] = []
    flaky_once = {"done": False}

    def fake_stage1(prompt: str, packet: dict[str, Any]) -> str:
        sid = str(packet["session_id"])
        calls.append(sid)
        if sid == "s-pre-a-anom" and not flaky_once["done"]:
            flaky_once["done"] = True
            return "not valid json at all"
        if sid == "s-pre-a-anom":
            return "```json\n" + _valid_rubric_json(
                outcome="blocked_false",
                efficiency="wasteful",
                complexity=4,
                stuck="tool_loop",
                refusal="invented_policy_blocker",
            ) + "\n```"
        return _valid_rubric_json(outcome="achieved", efficiency="efficient", complexity=3)

    s1_run = run_stage1_eval(
        eval_dir,
        out_dir=eval_dir,
        judge_model="fast-judge-1",
        evaluator=fake_stage1,
        max_workers=2,
        max_retries=2,
    )
    assert s1_run["failed"] == 0
    assert s1_run["evaluated"] == 6
    assert s1_run["cache_hits"] == 0
    assert len(calls) == 7  # 6 sessions + 1 retry

    # Second run must hit cache 100% with zero LLM calls
    calls.clear()
    s1_cached = run_stage1_eval(
        eval_dir,
        out_dir=eval_dir,
        judge_model="fast-judge-1",
        evaluator=fake_stage1,
    )
    assert s1_cached["cache_hits"] == 6
    assert s1_cached["evaluated"] == 0
    assert calls == []

    # Stage 2: dry-run builds programmatic aggregates & exemplars without LLM
    s2_dry = run_stage2_synthesis(
        cohort1,
        s1_run["results"],
        out_dir=eval_dir,
        packets_dir=eval_dir,
        synthesis_model="top-reasoner-1",
        dry_run=True,
    )
    assert s2_dry["dry_run"] is True
    assert s2_dry["aggregates"]["evaluated_sessions"] == 6
    assert s2_dry["aggregates"]["before_vs_after"] is not None
    assert (eval_dir / "stage2" / "input-bundle.json").is_file()
    assert (eval_dir / "stage2" / "prompt.md").is_file()

    bundle = build_stage2_bundle(cohort1, s1_run["results"], packets_dir=eval_dir)
    assert "stuck_loop" in bundle["exemplars"]
    assert "refusal_or_overcaution" in bundle["exemplars"]

    # Stage 2: live synthesis + cache hit on rerun
    synth_calls = 0

    def fake_stage2(prompt: str, bundle_doc: dict[str, Any]) -> str:
        nonlocal synth_calls
        synth_calls += 1
        return json.dumps({
            "executive_verdict": "Post-cutoff cohort showed higher efficiency.",
            "model_efficiency_findings": ["model-a achieved lower cost per task"],
            "model_over_model_pitfalls": ["model-a had 1 false refusal"],
            "refusal_and_overcaution_audit": ["1 invented_policy_blocker"],
            "tool_struggle_fixes": ["shell quoting guidance"],
            "operator_prompt_coaching": ["add acceptance criteria"],
            "dangling_loose_end_fixes": ["require mypy check"],
            "guidance_roi_verdict": "Positive ROI",
            "markdown_report": "## Executive Synthesis\nPositive ROI confirmed.",
        })

    s2_live = run_stage2_synthesis(
        cohort1,
        s1_run["results"],
        out_dir=eval_dir,
        packets_dir=eval_dir,
        synthesis_model="top-reasoner-1",
        evaluator=fake_stage2,
    )
    assert synth_calls == 1
    assert s2_live["cache_hit"] is False
    assert s2_live["synthesis_findings"]["guidance_roi_verdict"] == "Positive ROI"
    report_md = (eval_dir / "stage2" / "report.md").read_text(encoding="utf-8")
    assert "Positive ROI confirmed." in report_md

    s2_cached = run_stage2_synthesis(
        cohort1,
        s1_run["results"],
        out_dir=eval_dir,
        packets_dir=eval_dir,
        synthesis_model="top-reasoner-1",
        evaluator=fake_stage2,
    )
    assert synth_calls == 1
    assert s2_cached["cache_hit"] is True


def test_rubric_validation_and_anomaly_helpers() -> None:
    parsed = extract_json_object('Here is the result:\n{"a": 1, "b": {"c": "}"}}\nThanks!')
    assert parsed == {"a": 1, "b": {"c": "}"}}

    with pytest.raises(ValueError, match="complexity"):
        validate_rubric_result(
            {
                **json.loads(_valid_rubric_json()),
                "complexity": 9,
            },
            session_id="s1",
            packet_sha256="abc",
            judge_model="m1",
        )

    flags = classify_anomalies(
        {
            "health": {"likely_stuck": True, "max_identical_tool_retry_streak": 4},
            "behavior": {
                "model_switches": {"switch_count": 1},
                "human_interruptions": {"ask_user_count": 2, "operator_denial_count": 1},
                "friction": {"refusal_pretag_count": 1},
                "code_output": {"zero_code_change_high_spend": True},
                "operator_cadence": {"short_interval_correction_bursts": 1},
                "dangling_obligations": {"uncancelled_schedule_count": 1},
            },
        },
        outcome={
            "outcome_status": "linked",
            "worktree": {"abandoned": True},
            "pull_requests": [],
        },
    )
    assert set(flags) == {
        "likely_stuck",
        "high_retry_streak",
        "model_switch",
        "high_ask_user",
        "operator_denials",
        "refusal_or_filter",
        "zero_code_high_spend",
        "correction_burst",
        "dangling_obligations",
        "unmerged_or_abandoned",
    }


def test_review_regressions_redaction_balance_identity_cache_validation_dedup(
    tmp_path: Path,
) -> None:
    # 1. Default runner supplies a prompt value after -p (never immediately --model)
    p_idx = DEFAULT_STAGE1_COMMAND.index("-p")
    assert not DEFAULT_STAGE1_COMMAND[p_idx + 1].startswith("-")
    out_stdin = invoke_headless_command(
        [
            sys.executable,
            "-c",
            "import sys; print(sys.stdin.read().strip() + ':' + sys.argv[1])",
            "{model}",
        ],
        model="fast-m",
        prompt="hello-stdin",
    )
    assert out_stdin.strip() == "hello-stdin:fast-m"
    out_file = invoke_headless_command(
        [
            sys.executable,
            "-c",
            "import pathlib, sys; print(pathlib.Path(sys.argv[1]).read_text())",
            "{prompt_file}",
        ],
        model="fast-m",
        prompt="hello-file",
    )
    assert out_file.strip() == "hello-file"

    # 2. Checkpoint & workspace summary secret redaction + duplicate session_id across hosts
    corpus = tmp_path / "sessions"
    secret_a = "ghp_" + "A" * 36
    secret_b = "ghp_" + "B" * 36
    sdir_a = _write_live_session(
        corpus / "host-a" / "session-state",
        "dup-sess",
        _make_events("dup-sess", model="model-a", started_at="2026-12-17T08:00:00Z"),
    )
    (sdir_a / "workspace.yaml").write_text(
        f"id: dup-sess\ncwd: /repo/app\nbranch: feat/a\nsummary: token {secret_a}\n",
        encoding="utf-8",
    )
    cp_dir = sdir_a / "checkpoints"
    cp_dir.mkdir(exist_ok=True)
    (cp_dir / "01-cp.md").write_text(f"Saved auth {secret_b}\n", encoding="utf-8")

    _write_live_session(
        corpus / "host-b" / "session-state",
        "dup-sess",
        _make_events("dup-sess", model="model-b", started_at="2026-12-20T08:00:00Z"),
    )
    _write_live_session(
        corpus / "host-a" / "session-state",
        "m-a-post",
        _make_events("m-a-post", model="model-a", started_at="2026-12-20T09:00:00Z"),
    )
    _write_live_session(
        corpus / "host-b" / "session-state",
        "m-b-pre",
        _make_events("m-b-pre", model="model-b", started_at="2026-12-17T09:00:00Z"),
    )

    rc = load_rate_card(_make_rate_card(tmp_path / "rates.json"))
    analytics_dir = tmp_path / "analytics"
    compile_daily_analytics(out_dir=analytics_dir, corpus_root=corpus, rate_card=rc)

    # 3. Model-first balance: target_size=2 with 2 models picks 1 from each model
    balanced = select_eval_cohort(
        analytics_dir,
        target_size=2,
        anomaly_share=0.0,
        compare_cutoff="2026-12-19T00:00:00Z",
        rate_card=rc,
    )
    assert balanced["model_counts"] == {"model-a": 1, "model-b": 1}

    # 4. Duplicate session_id across machines gets distinct packet files & redacted secrets
    all_cohort = select_eval_cohort(analytics_dir, target_size=4, anomaly_share=0.0, rate_card=rc)
    eval_dir = tmp_path / "eval"
    manifest = build_eval_packets(
        all_cohort, analytics_dir=analytics_dir, out_dir=eval_dir, corpus_root=corpus, rate_card=rc
    )
    assert manifest["built_count"] == 4
    dup_files = [e["packet_file"] for e in manifest["packets"] if e["session_id"] == "dup-sess"]
    assert len(set(dup_files)) == 2
    pkt_a_path = eval_dir / "packets" / "host-a__dup-sess.json"
    pkt_a = json.loads(pkt_a_path.read_text(encoding="utf-8"))
    assert secret_a not in pkt_a["transcript_markdown"]
    assert secret_b not in pkt_a["transcript_markdown"]

    # 5. Editing a packet invalidates Stage-1 cache even when old packet_sha256 field is unchanged
    eval_calls = 0

    def _eval_s1(prompt: str, pkt: dict[str, Any]) -> str:
        nonlocal eval_calls
        eval_calls += 1
        return _valid_rubric_json()

    run_stage1_eval(eval_dir, out_dir=eval_dir, judge_model="fast-j", evaluator=_eval_s1)
    assert eval_calls == 4
    pkt_a["transcript_markdown"] += "\nEdited line"
    (eval_dir / "packets" / "host-a__dup-sess.json").write_text(
        json.dumps(pkt_a), encoding="utf-8"
    )
    res_after_edit = run_stage1_eval(
        eval_dir, out_dir=eval_dir, judge_model="fast-j", evaluator=_eval_s1
    )
    assert res_after_edit["evaluated"] == 1
    assert res_after_edit["cache_hits"] == 3

    # 6. Stage 2 rejects unmatched session_id & incomplete synthesis JSON (fresh + cached)
    with pytest.raises(ValueError, match="not present in the supplied cohort"):
        build_stage2_bundle(all_cohort, [{"session_id": "foreign-session"}])

    with pytest.raises(ValueError, match="non-empty string"):
        validate_synthesis_findings({})

    with pytest.raises(ValueError, match="non-empty string"):
        run_stage2_synthesis(
            all_cohort,
            res_after_edit["results"],
            out_dir=eval_dir,
            synthesis_model="top-m",
            evaluator=lambda _p, _b: "{}",
        )

    # 7. Shared session-less worktree_id outcome deduplicates worktree counts & unsettled claims
    outcomes_path = tmp_path / "shared_wt.json"
    outcomes_path.write_text(
        json.dumps({
            "schema": SESSION_OUTCOMES_SCHEMA,
            "version": 1,
            "records": [
                {
                    "worktree_id": "wt-shared",
                    "worktree": {"finalized": True, "unsettled_claims": 2, "abandoned": False},
                }
            ],
        }),
        encoding="utf-8",
    )
    idx_shared = load_session_outcomes(outcomes_path)
    agg = aggregate_outcomes(
        [
            {
                "session_id": "s1",
                "worktree_id": "wt-shared",
                "usage": {"by_model": {"m1": {"calls": 1}}},
            },
            {
                "session_id": "s2",
                "worktree_id": "wt-shared",
                "usage": {"by_model": {"m1": {"calls": 1}}},
            },
        ],
        idx_shared,
    )
    assert agg["linked_sessions"] == 2
    assert agg["worktrees_linked"] == 1
    assert agg["worktrees_finalized"] == 1
    assert agg["total_unsettled_claims"] == 2
    assert agg["by_model"]["m1"]["worktrees_linked"] == 1

    # 8. Strict boolean validation on worktree outcomes & partial pricing stays None
    bad_bool_path = tmp_path / "bad_bool.json"
    bad_bool_path.write_text(
        json.dumps({
            "schema": SESSION_OUTCOMES_SCHEMA,
            "version": 1,
            "records": [{"session_id": "s1", "worktree": {"finalized": "false"}}],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="JSON boolean"):
        load_session_outcomes(bad_bool_path)

    partial_agg = aggregate_outcomes(
        [
            {
                "session_id": "s1",
                "worktree_id": "wt-shared",
                "usage": {
                    "by_model": {
                        "model-a": {"calls": 1, "input_tokens": 1000, "output_tokens": 100},
                        "unpriced-m": {"calls": 1, "input_tokens": 1000, "output_tokens": 100},
                    }
                },
            }
        ],
        idx_shared,
        rate_card=rc,
    )
    assert partial_agg["cost_usd_all_sessions"] is None
    assert partial_agg["usd_per_merged_pr"] is None

    # 9. Missing packets_dir or missing manifest-listed packet raises FileNotFoundError
    with pytest.raises(FileNotFoundError, match="packets directory not found"):
        run_stage1_eval(tmp_path / "does-not-exist", out_dir=eval_dir, judge_model="fast-j")
    bad_manifest_dir = tmp_path / "broken-packets"
    bad_manifest_dir.mkdir()
    (bad_manifest_dir / "packets-manifest.json").write_text(
        json.dumps({"packets": [{"packet_file": "packets/missing.json"}]}), encoding="utf-8"
    )
    with pytest.raises(FileNotFoundError, match="manifest-listed packet file not found"):
        run_stage1_eval(bad_manifest_dir, out_dir=eval_dir, judge_model="fast-j")

    # 10. Branch-based outcomes join & order-independent worktree reconciliation
    branch_outcomes = tmp_path / "branch_outcomes.json"
    branch_outcomes.write_text(
        json.dumps({
            "schema": SESSION_OUTCOMES_SCHEMA,
            "version": 1,
            "records": [
                {
                    "branch": "feat/only-branch",
                    "repository": "org/app",
                    "pull_requests": [{"ref": "org/app#77", "state": "merged"}],
                },
                {
                    "session_id": "s-early",
                    "worktree_id": "wt-rec",
                    "worktree": {"finalized": False, "unsettled_claims": 3, "abandoned": False},
                },
                {
                    "session_id": "s-late",
                    "worktree_id": "wt-rec",
                    "worktree": {"finalized": True, "unsettled_claims": 0, "abandoned": False},
                },
            ],
        }),
        encoding="utf-8",
    )
    b_idx = load_session_outcomes(branch_outcomes)
    resolved_branch = resolve_session_outcome(
        {"session_id": "unseen", "branch": "feat/only-branch", "repository": "org/app"},
        b_idx,
    )
    assert resolved_branch["outcome_status"] == "linked"
    assert resolved_branch["pull_requests"][0]["ref"] == "org/app#77"

    s_early = {
        "session_id": "s-early",
        "worktree_id": "wt-rec",
        "usage": {"by_model": {"m1": {"calls": 1}}},
    }
    s_late = {
        "session_id": "s-late",
        "worktree_id": "wt-rec",
        "usage": {"by_model": {"m1": {"calls": 1}}},
    }
    agg_fwd = aggregate_outcomes([s_early, s_late], b_idx)
    agg_rev = aggregate_outcomes([s_late, s_early], b_idx)
    assert agg_fwd == agg_rev
    assert agg_fwd["worktrees_finalized"] == 1
    assert agg_fwd["total_unsettled_claims"] == 0

    # 11. Explicit machine mismatch rejected in Stage 2 + packet-bound hash verification
    with pytest.raises(ValueError, match="not present in the supplied cohort"):
        build_stage2_bundle(
            all_cohort,
            [{"session_id": "m-a-post", "machine": "host-wrong"}],
        )
    # Tampering packet after Stage-1 triggers packet hash mismatch in Stage 2
    tampered = json.loads(pkt_a_path.read_text(encoding="utf-8"))
    tampered["transcript_markdown"] += "\nTampered post-stage1"
    pkt_a_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="packet hash mismatch"):
        build_stage2_bundle(all_cohort, res_after_edit["results"], packets_dir=eval_dir)



