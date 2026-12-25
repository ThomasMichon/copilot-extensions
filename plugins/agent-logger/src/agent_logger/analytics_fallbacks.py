"""Fallback usage-accounting loaders and session summary builders."""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from typing import Any

from agent_logger.analytics_pricing import (
    RateCard,
    UsageBucket,
    finalize_guidance_lists,
    finalize_model_map,
    parse_iso_timestamp,
    percentile,
    safe_float,
    safe_int,
)


def populate_fallback_accounting(
    *,
    prepared: Any,
    shutdown_snapshot: dict[str, Any] | None,
    shutdown_ts: datetime | None,
    last_ts: datetime | None,
    first_ts: datetime | None,
    selected_model: str,
    add_to_store: Callable[..., None],
) -> tuple[
    str,
    dict[str, UsageBucket],
    dict[str, dict[str, UsageBucket]],
    int | None,
]:
    """Populate model/day usage buckets from usage-evidence or shutdown snapshot."""
    accounting_source = "none"
    model_buckets: dict[str, UsageBucket] = defaultdict(UsageBucket)
    day_model_buckets: dict[str, dict[str, UsageBucket]] = defaultdict(
        lambda: defaultdict(UsageBucket)
    )
    first_turn_input_tokens: int | None = None

    ev_records = prepared.read_usage_evidence()
    if ev_records:
        accounting_source = "usage-evidence"
        for rec in ev_records:
            vals = rec.get("values")
            if not isinstance(vals, dict):
                continue
            mult = safe_int(rec.get("multiplicity") or 1) or 1
            in_tot = safe_int(vals.get("input_tokens")) * mult
            cr = safe_int(vals.get("cache_read_tokens")) * mult
            cw = safe_int(vals.get("cache_write_tokens")) * mult
            out_t = safe_int(vals.get("output_tokens")) * mult
            reas = safe_int(vals.get("reasoning_tokens")) * mult
            u_in = (in_tot - cr - cw) if in_tot >= cr + cw else in_tot
            if in_tot < u_in + cr + cw:
                in_tot = u_in + cr + cw
            is_sub = bool(vals.get("parent_tool_call_id") or vals.get("agent_id"))
            if first_turn_input_tokens is None and not is_sub and in_tot > 0:
                first_turn_input_tokens = in_tot
            add_to_store(
                model_buckets,
                day_model_buckets,
                ts=parse_iso_timestamp(vals.get("created_at")),
                model=str(vals.get("model") or selected_model or "unknown"),
                uncached_input=u_in,
                input_total=in_tot,
                cache_read=cr,
                cache_write=cw,
                output=out_t,
                reasoning=reas,
                nano_aiu=safe_int(vals.get("total_nano_aiu")) * mult,
                multiplier=safe_float(vals.get("request_multiplier")) * mult,
                duration_ms=safe_float(vals.get("duration_ms")) * mult,
                is_subagent=is_sub,
                calls=mult,
            )
    elif shutdown_snapshot is not None:
        mmetrics = shutdown_snapshot.get("modelMetrics")
        if isinstance(mmetrics, dict) and mmetrics:
            accounting_source = "shutdown-snapshot"
            snap_dur_ms = safe_float(shutdown_snapshot.get("totalApiDurationMs"))
            total_reqs = sum(
                safe_int(m.get("requests", {}).get("count"))
                for m in mmetrics.values()
                if isinstance(m, dict)
            )
            for model_name, metrics_entry in mmetrics.items():
                if not isinstance(metrics_entry, dict):
                    continue
                usage_part = metrics_entry.get("usage") or {}
                reqs_part = metrics_entry.get("requests") or {}
                req_count = safe_int(reqs_part.get("count"))
                in_tot = safe_int(usage_part.get("inputTokens"))
                cr = safe_int(usage_part.get("cacheReadTokens"))
                cw = safe_int(usage_part.get("cacheWriteTokens"))
                out_t = safe_int(usage_part.get("outputTokens"))
                reas = safe_int(usage_part.get("reasoningTokens"))
                td = metrics_entry.get("tokenDetails")
                if isinstance(td, dict) and isinstance(td.get("input"), dict):
                    u_in = safe_int(td["input"].get("tokenCount"))
                else:
                    u_in = (in_tot - cr - cw) if in_tot >= cr + cw else in_tot
                alloc_dur = (
                    (snap_dur_ms * (req_count / total_reqs)) if total_reqs > 0 else 0.0
                )
                add_to_store(
                    model_buckets,
                    day_model_buckets,
                    ts=shutdown_ts or last_ts or first_ts,
                    model=str(model_name),
                    uncached_input=u_in,
                    input_total=in_tot,
                    cache_read=cr,
                    cache_write=cw,
                    output=out_t,
                    reasoning=reas,
                    nano_aiu=safe_int(metrics_entry.get("totalNanoAiu")),
                    multiplier=safe_float(reqs_part.get("cost")),
                    duration_ms=alloc_dur,
                    calls=max(1, req_count),
                )

    return accounting_source, model_buckets, day_model_buckets, first_turn_input_tokens


def finalize_tools_summary(
    tool_stats: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], int, int, float, int]:
    """Summarize per-tool calls, failure rates, duration percentiles, and errors."""
    tools_out: dict[str, dict[str, Any]] = {}
    total_tool_calls = 0
    total_tool_failures = 0
    total_tool_duration_ms = 0.0
    total_tool_result_tokens = 0
    for tname in sorted(tool_stats):
        entry = tool_stats[tname]
        calls_n = entry["calls"]
        fails_n = entry["failures"]
        durs = entry["durations_ms"]
        sum_dur = entry["duration_sum_ms"]
        total_tool_calls += calls_n
        total_tool_failures += fails_n
        total_tool_duration_ms += sum_dur
        total_tool_result_tokens += entry["result_tokens"]
        tools_out[tname] = {
            "calls": calls_n,
            "failures": fails_n,
            "failure_rate": round(fails_n / calls_n, 4) if calls_n > 0 else 0.0,
            "total_duration_ms": round(sum_dur, 2),
            "p50_duration_ms": percentile(durs, 50),
            "p95_duration_ms": percentile(durs, 95),
            "max_duration_ms": (
                round(entry["duration_max_ms"], 2)
                if entry["duration_max_ms"] is not None
                else None
            ),
            "duration_samples": len(durs),
            "total_result_tokens": entry["result_tokens"],
            "max_consecutive_failures": entry["max_consecutive_failures"],
            "top_errors": [
                {"signature": sig, "count": cnt}
                for sig, cnt in entry["errors"].most_common(3)
            ],
        }
    return (
        tools_out,
        total_tool_calls,
        total_tool_failures,
        total_tool_duration_ms,
        total_tool_result_tokens,
    )


def build_guidance_summary(
    *,
    first_turn_input_tokens: int | None,
    tool_baseline_count: int | None,
    tool_token_counts: list[int],
    available_tool_counts: list[int],
    system_token_snapshots: list[int],
    tool_def_token_snapshots: list[int],
    instruction_updates: dict[str, dict[str, Any]],
    skills_invoked: dict[str, dict[str, Any]],
    guidance_files_read: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Assemble the session guidance footprint and ingestion summary."""
    inst_list, skills_list, files_list, total_guidance_est = finalize_guidance_lists(
        instruction_updates, skills_invoked, guidance_files_read
    )
    return {
        "first_turn_input_tokens": first_turn_input_tokens,
        "tool_baseline_count": tool_baseline_count,
        "tool_token_count": {
            "samples": len(tool_token_counts),
            "first": tool_token_counts[0] if tool_token_counts else None,
            "min": min(tool_token_counts) if tool_token_counts else None,
            "median": (
                round(statistics.median(tool_token_counts), 1) if tool_token_counts else None
            ),
            "max": max(tool_token_counts) if tool_token_counts else None,
        },
        "available_tool_count": {
            "samples": len(available_tool_counts),
            "first": available_tool_counts[0] if available_tool_counts else None,
            "median": (
                round(statistics.median(available_tool_counts), 1)
                if available_tool_counts
                else None
            ),
            "max": max(available_tool_counts) if available_tool_counts else None,
        },
        "compaction_system_tokens_median": (
            round(statistics.median(system_token_snapshots), 1)
            if system_token_snapshots
            else None
        ),
        "compaction_tool_def_tokens_median": (
            round(statistics.median(tool_def_token_snapshots), 1)
            if tool_def_token_snapshots
            else None
        ),
        "instruction_updates": inst_list,
        "skills_invoked": skills_list,
        "guidance_files_read": files_list,
        "total_guidance_ingested_tokens_est": total_guidance_est,
    }


def build_by_day_summary(
    *,
    day_model_buckets: dict[str, dict[str, UsageBucket]],
    day_turn_counts: dict[str, int],
    day_tool_counts: dict[str, int],
    day_tool_failures: dict[str, int],
    day_active_ms: dict[str, float],
    day_guidance: dict[str, dict[str, dict[str, dict[str, Any]]]],
    rate_card: RateCard | None,
) -> dict[str, dict[str, Any]]:
    """Assemble per-day usage, turn, tool, and guidance slices for a session."""
    all_days = sorted(
        set(day_model_buckets)
        | set(day_turn_counts)
        | set(day_tool_counts)
        | set(day_active_ms)
        | set(day_guidance)
    )
    by_day_out: dict[str, dict[str, Any]] = {}
    empty_day: dict[str, dict[str, dict[str, Any]]] = {
        "instruction_updates": {},
        "skills_invoked": {},
        "guidance_files_read": {},
    }
    for d in all_days:
        d_models, d_totals = finalize_model_map(
            day_model_buckets.get(d, {}),
            rate_card=rate_card,
            active_duration_ms=day_active_ms.get(d) or None,
        )
        dg = day_guidance.get(d) or empty_day
        d_inst, d_skills, d_files, d_est = finalize_guidance_lists(
            dg["instruction_updates"], dg["skills_invoked"], dg["guidance_files_read"]
        )
        by_day_out[d] = {
            "turns": day_turn_counts.get(d, 0),
            "tool_calls": day_tool_counts.get(d, 0),
            "tool_failures": day_tool_failures.get(d, 0),
            "active_duration_ms": round(day_active_ms.get(d, 0.0), 2),
            "totals": d_totals,
            "by_model": d_models,
            "guidance": {
                "instruction_updates": d_inst,
                "skills_invoked": d_skills,
                "guidance_files_read": d_files,
                "total_guidance_ingested_tokens_est": d_est,
            },
        }
    return by_day_out
