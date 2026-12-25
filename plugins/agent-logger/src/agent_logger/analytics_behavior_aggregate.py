"""Cross-session aggregation and pricing helpers for analytics schema v3 behavior."""

from __future__ import annotations

from collections import Counter
from typing import Any

ZERO_CODE_HIGH_SPEND_TOKENS = 500_000
ZERO_CODE_HIGH_SPEND_USD = 2.0


def is_zero_code_high_spend(
    *, has_code_changes: bool, total_tokens: int, cost_usd: float | None
) -> bool:
    if has_code_changes:
        return False
    return bool(
        total_tokens >= ZERO_CODE_HIGH_SPEND_TOKENS
        or (cost_usd is not None and cost_usd >= ZERO_CODE_HIGH_SPEND_USD)
    )


def recompute_behavior_for_pricing(
    behavior: dict[str, Any] | None,
    *,
    total_tokens: int,
    cost_usd: float | None,
) -> dict[str, Any] | None:
    """Return a copy of *behavior* with ``zero_code_change_high_spend`` recomputed."""
    if not isinstance(behavior, dict):
        return behavior
    co = behavior.get("code_output")
    if not isinstance(co, dict):
        return behavior
    updated_co = dict(co)
    updated_co["zero_code_change_high_spend"] = is_zero_code_high_spend(
        has_code_changes=bool(co.get("has_code_changes")),
        total_tokens=total_tokens,
        cost_usd=cost_usd,
    )
    updated = dict(behavior)
    updated["code_output"] = updated_co
    return updated


def aggregate_behavior(
    session_docs: list[dict[str, Any]],
    *,
    rate_card: Any | None = None,
) -> dict[str, Any]:
    """Aggregate v3 behavioral signals across a list of lifetime session analytics docs."""
    from agent_logger.analytics_aggregate import aggregate_model_maps

    sessions_with_behavior = 0
    total_turns = 0

    cache_breaks = 0
    wasted_cw = 0
    breaks_by_model: Counter[str] = Counter()
    breaks_by_reason: Counter[str] = Counter()
    rewrite_sources: Counter[str] = Counter()

    switch_count = 0
    effort_switch_count = 0
    sessions_with_switch = 0
    transitions: Counter[str] = Counter()
    switched_away_from: Counter[str] = Counter()
    model_session_presence: Counter[str] = Counter()

    ask_user_total = 0
    ask_user_autopilot = 0
    human_responses = 0
    operator_denials = 0

    files_modified = 0
    lines_added = 0
    lines_removed = 0
    sessions_with_code = 0
    zero_code_high_spend = 0
    task_complete_total = 0

    warnings_total = 0
    warnings_by_type: Counter[str] = Counter()
    errors_total = 0
    errors_by_type: Counter[str] = Counter()
    content_filters = 0
    sandbox_denials = 0
    permission_denials = 0
    shell_calls = 0
    shell_nonzero = 0
    refusal_pretags = 0
    false_blocker_pretags = 0

    human_msgs = 0
    followup_steers = 0
    mid_turn_steers = 0
    correction_bursts = 0
    auto_msgs = 0
    auto_by_source: Counter[str] = Counter()

    uncancelled_schedules = 0
    failed_subagents = 0
    orphaned_subagents = 0
    unstopped_async_shells = 0
    unclosed_tool_calls = 0
    unclosed_turns = 0
    ended_mid_turn_sessions = 0
    unfinished_autopilot = 0

    for doc in session_docs:
        b = doc.get("behavior")
        if not isinstance(b, dict):
            continue
        sessions_with_behavior += 1
        total_turns += int((doc.get("turns") or {}).get("assistant_turns") or 0)
        for mname, mdata in ((doc.get("usage") or {}).get("by_model") or {}).items():
            if isinstance(mdata, dict):
                total_m_calls = int(mdata.get("calls") or 0)
                sub_m_calls = int(mdata.get("subagent_calls") or 0)
                if total_m_calls > sub_m_calls:
                    model_session_presence[str(mname)] += 1

        cs = b.get("cache_stability") or {}
        cache_breaks += int(cs.get("cache_break_count") or 0)
        wasted_cw += int(cs.get("estimated_wasted_cache_write_tokens") or 0)
        for k, v in (cs.get("breaks_by_model") or {}).items():
            breaks_by_model[str(k)] += int(v or 0)
        for k, v in (cs.get("breaks_by_reason") or {}).items():
            breaks_by_reason[str(k)] += int(v or 0)
        for k, v in (cs.get("rewrite_sources") or {}).items():
            rewrite_sources[str(k)] += int(v or 0)

        ms = b.get("model_switches") or {}
        sc = int(ms.get("switch_count") or 0)
        switch_count += sc
        effort_switch_count += int(ms.get("effort_switch_count") or 0)
        if sc > 0:
            sessions_with_switch += 1
        for k, v in (ms.get("transitions") or {}).items():
            transitions[str(k)] += int(v or 0)
        for k, v in (ms.get("switched_away_from") or {}).items():
            switched_away_from[str(k)] += int(v or 0)

        hi = b.get("human_interruptions") or {}
        ask_user_total += int(hi.get("ask_user_count") or 0)
        ask_user_autopilot += int(hi.get("ask_user_in_autopilot_count") or 0)
        human_responses += int(hi.get("human_response_count") or 0)
        operator_denials += int(hi.get("operator_denial_count") or 0)

        co = b.get("code_output") or {}
        files_modified += int(co.get("files_modified_count") or 0)
        lines_added += int(co.get("lines_added") or 0)
        lines_removed += int(co.get("lines_removed") or 0)
        task_complete_total += int(co.get("task_complete_count") or 0)
        has_code = bool(co.get("has_code_changes"))
        if has_code:
            sessions_with_code += 1
        if rate_card is not None:
            usage = doc.get("usage") or {}
            act_ms = float((doc.get("turns") or {}).get("active_duration_ms") or 0.0)
            _, repriced_totals = aggregate_model_maps(
                [usage.get("by_model") or {}],
                rate_card=rate_card,
                active_duration_ms=act_ms,
            )
            eff_tokens = int(repriced_totals.get("total_tokens") or 0)
            eff_cost = repriced_totals.get("cost_usd")
            is_zchs = is_zero_code_high_spend(
                has_code_changes=has_code, total_tokens=eff_tokens, cost_usd=eff_cost
            )
        else:
            totals_doc = (doc.get("usage") or {}).get("totals") or {}
            if "total_tokens" in totals_doc:
                is_zchs = is_zero_code_high_spend(
                    has_code_changes=has_code,
                    total_tokens=int(totals_doc.get("total_tokens") or 0),
                    cost_usd=totals_doc.get("cost_usd"),
                )
            else:
                is_zchs = bool(co.get("zero_code_change_high_spend"))
        if is_zchs:
            zero_code_high_spend += 1

        fr = b.get("friction") or {}
        warnings_total += int(fr.get("warnings_total") or 0)
        for k, v in (fr.get("warnings_by_type") or {}).items():
            warnings_by_type[str(k)] += int(v or 0)
        errors_total += int(fr.get("errors_total") or 0)
        for k, v in (fr.get("errors_by_type") or {}).items():
            errors_by_type[str(k)] += int(v or 0)
        content_filters += int(fr.get("content_filter_triggered_count") or 0)
        sandbox_denials += int(fr.get("sandbox_denial_count") or 0)
        permission_denials += int(fr.get("permission_denial_count") or 0)
        shell_calls += int(fr.get("shell_calls") or 0)
        shell_nonzero += int(fr.get("shell_nonzero_exits") or 0)
        refusal_pretags += int(fr.get("refusal_pretag_count") or 0)
        false_blocker_pretags += int(fr.get("false_blocker_pretag_count") or 0)

        oc = b.get("operator_cadence") or {}
        human_msgs += int(oc.get("human_message_count") or 0)
        followup_steers += int(oc.get("followup_steer_count") or 0)
        mid_turn_steers += int(oc.get("mid_turn_steering_count") or 0)
        correction_bursts += int(oc.get("short_interval_correction_bursts") or 0)
        auto_msgs += int(oc.get("automated_message_count") or 0)
        for k, v in (oc.get("automated_by_source") or {}).items():
            auto_by_source[str(k)] += int(v or 0)

        do = b.get("dangling_obligations") or {}
        uncancelled_schedules += int(do.get("uncancelled_schedule_count") or 0)
        failed_subagents += int(do.get("failed_subagent_count") or 0)
        orphaned_subagents += int(do.get("orphaned_subagent_count") or 0)
        unstopped_async_shells += int(do.get("unstopped_async_shells") or 0)
        unclosed_tool_calls += int(do.get("unclosed_tool_calls") or 0)
        unclosed_turns += int(do.get("unclosed_turns") or 0)
        if do.get("ended_mid_turn"):
            ended_mid_turn_sessions += 1
        if do.get("unfinished_autopilot"):
            unfinished_autopilot += 1

    switch_away_rate_by_model = {
        m: round(switched_away_from[m] / model_session_presence[m], 4)
        for m in sorted(switched_away_from)
        if model_session_presence.get(m, 0) > 0
    }

    return {
        "sessions_with_behavior": sessions_with_behavior,
        "cache_stability": {
            "cache_break_count": cache_breaks,
            "breaks_by_model": dict(sorted(breaks_by_model.items())),
            "breaks_by_reason": dict(sorted(breaks_by_reason.items())),
            "rewrite_sources": dict(sorted(rewrite_sources.items())),
            "estimated_wasted_cache_write_tokens": wasted_cw,
        },
        "model_switches": {
            "switch_count": switch_count,
            "effort_switch_count": effort_switch_count,
            "sessions_with_switch": sessions_with_switch,
            "transitions": dict(sorted(transitions.items())),
            "switched_away_from": dict(sorted(switched_away_from.items())),
            "switch_away_rate_by_model": switch_away_rate_by_model,
        },
        "human_interruptions": {
            "ask_user_count": ask_user_total,
            "ask_user_in_autopilot_count": ask_user_autopilot,
            "human_response_count": human_responses,
            "operator_denial_count": operator_denials,
            "interruption_rate_per_turn": (
                round((ask_user_total + operator_denials) / total_turns, 4)
                if total_turns > 0
                else None
            ),
        },
        "code_output": {
            "files_modified_count": files_modified,
            "lines_added": lines_added,
            "lines_removed": lines_removed,
            "sessions_with_code_changes": sessions_with_code,
            "zero_code_change_high_spend_sessions": zero_code_high_spend,
            "task_complete_count": task_complete_total,
        },
        "friction": {
            "warnings_total": warnings_total,
            "warnings_by_type": dict(sorted(warnings_by_type.items())),
            "errors_total": errors_total,
            "errors_by_type": dict(sorted(errors_by_type.items())),
            "content_filter_triggered_count": content_filters,
            "sandbox_denial_count": sandbox_denials,
            "permission_denial_count": permission_denials,
            "shell_calls": shell_calls,
            "shell_nonzero_exits": shell_nonzero,
            "shell_nonzero_exit_rate": (
                round(shell_nonzero / shell_calls, 4) if shell_calls > 0 else None
            ),
            "refusal_pretag_count": refusal_pretags,
            "false_blocker_pretag_count": false_blocker_pretags,
        },
        "operator_cadence": {
            "human_message_count": human_msgs,
            "followup_steer_count": followup_steers,
            "mid_turn_steering_count": mid_turn_steers,
            "short_interval_correction_bursts": correction_bursts,
            "automated_message_count": auto_msgs,
            "automated_by_source": dict(sorted(auto_by_source.items())),
        },
        "dangling_obligations": {
            "uncancelled_schedule_count": uncancelled_schedules,
            "failed_subagent_count": failed_subagents,
            "orphaned_subagent_count": orphaned_subagents,
            "unstopped_async_shells": unstopped_async_shells,
            "unclosed_tool_calls": unclosed_tool_calls,
            "unclosed_turns": unclosed_turns,
            "ended_mid_turn_sessions": ended_mid_turn_sessions,
            "unfinished_autopilot_sessions": unfinished_autopilot,
        },
    }
