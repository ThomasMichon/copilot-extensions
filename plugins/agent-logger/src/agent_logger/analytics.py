"""Programmatic per-session token, cost, guidance, tool, subagent, and behavioral analytics.

Streams a Copilot CLI session (live directory or compressed archive via
:mod:`agent_logger.sessions`) one JSONL event at a time with bounded in-memory
accumulators. Produces a content-free, schema-versioned JSON document
(``agent-logger.session-analytics``, v3).
"""

from __future__ import annotations

import json
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics_behavior import BehaviorAccumulator
from agent_logger.analytics_pricing import (
    RATE_CARD_SCHEMA as RATE_CARD_SCHEMA,
)
from agent_logger.analytics_pricing import (
    RATE_CARD_VERSION as RATE_CARD_VERSION,
)
from agent_logger.analytics_pricing import (
    ModelRate as ModelRate,
)
from agent_logger.analytics_pricing import (
    RateCard as RateCard,
)
from agent_logger.analytics_pricing import (
    UsageBucket,
    args_fingerprint,
    build_session_provenance,
    day_for_dt,
    error_signature,
    extract_nano_aiu,
    extract_repo_name,
    extract_token_split,
    extract_worktree_id,
    finalize_guidance_lists,
    finalize_model_map,
    open_analytics_session,
    parse_iso_timestamp,
    path_to_ref,
    percentile,
    resolve_timezone,
    safe_float,
    safe_int,
    split_duration_by_day,
)
from agent_logger.analytics_pricing import (
    classify_guidance_path as classify_guidance_path,
)
from agent_logger.analytics_pricing import (
    load_rate_card as load_rate_card,
)
from agent_logger.analytics_pricing import (
    price_usage_bucket as price_usage_bucket,
)
from agent_logger.secret_patterns import redact

SESSION_ANALYTICS_SCHEMA = "agent-logger.session-analytics"
SESSION_ANALYTICS_VERSION = 3

_MAX_SINGLE_TURN_MS = 30 * 60 * 1000  # 30 minutes
_MAX_DEDUP_IDS = 100_000
_MAX_DURATION_SAMPLES = 2048
_MAX_FOOTPRINT_SAMPLES = 4096
_RETRY_STREAK_MIN = 3

_READ_TOOL_NAMES = frozenset({"view", "read", "read_file", "get_file", "view_file"})
_TRACKED_EVENT_TYPES = frozenset({
    "session.start",
    "session.title_changed",
    "session.mode_changed",
    "session.model_change",
    "session.task_complete",
    "session.tool_baseline",
    "session.usage_checkpoint",
    "session.warning",
    "session.error",
    "session.schedule_created",
    "session.schedule_cancelled",
    "user.message",
    "human_response.recorded",
    "assistant.turn_start",
    "assistant.turn_end",
    "assistant.message",
    "session.usage_record",
    "assistant.usage",
    "session.compaction_complete",
    "session.context_cleared",
    "instruction.update",
    "skill.invoked",
    "skill.invoked_ref",
    "tool.execution_start",
    "tool.execution_complete",
    "subagent.started",
    "subagent.completed",
    "subagent.failed",
    "session.shutdown",
})
_TRACKED_EVENT_FAST_RE = re.compile(
    '"(?:' + "|".join(re.escape(t) for t in sorted(_TRACKED_EVENT_TYPES)) + ')"'
)


def _new_guidance_day() -> dict[str, dict[str, dict[str, Any]]]:
    return {"instruction_updates": {}, "skills_invoked": {}, "guidance_files_read": {}}


def analyze_session(
    session: Path | sessions.SessionRef,
    *,
    machine: str | None = None,
    rate_card: RateCard | None = None,
    tz_name: str | None = None,
    since_cutoff_epoch: float | None = None,
    include_summaries: bool = False,
    source_layout: str | None = None,
    venue_kind: str | None = None,
) -> dict[str, Any]:
    """Stream one session and return its structured analytics document.

    By default free-text summaries/titles are omitted (``summary: None``) so
    exported analytics stay strictly content-free. Pass
    ``include_summaries=True`` to include redacted summaries explicitly.
    """
    ref = session if isinstance(session, sessions.SessionRef) else path_to_ref(session)
    tz = resolve_timezone(tz_name)
    with open_analytics_session(ref, since_cutoff_epoch=since_cutoff_epoch) as prepared:
        return _analyze_prepared_session(
            ref, prepared, tz, tz_name, machine, rate_card, include_summaries,
            source_layout, venue_kind,
        )


def _analyze_prepared_session(
    ref: sessions.SessionRef, prepared: Any, tz: Any, tz_name: str | None,
    machine: str | None, rate_card: RateCard | None, include_summaries: bool,
    source_layout: str | None, venue_kind: str | None,
) -> dict[str, Any]:
    workspace, origin, session_id = prepared.workspace, prepared.origin, ref.id
    cwd = workspace.get("cwd") or ""
    git_root = workspace.get("git_root") or ""
    branch = workspace.get("branch") or ""
    repository = workspace.get("repository") or ""
    raw_summary = workspace.get("summary") or ""
    copilot_version = selected_model = reasoning_effort = context_tier = ""
    first_ts: datetime | None = parse_iso_timestamp(workspace.get("created_at"))
    last_ts: datetime | None = parse_iso_timestamp(workspace.get("updated_at"))

    # Separate primary (session.usage_record) and fallback (assistant.usage)
    # accumulators so event ordering can never double-count requests.
    seen_primary_ids: set[str] = set()
    seen_fallback_ids: set[str] = set()
    dedup_capped = False
    primary_models: dict[str, UsageBucket] = defaultdict(UsageBucket)
    primary_day_models: dict[str, dict[str, UsageBucket]] = defaultdict(
        lambda: defaultdict(UsageBucket)
    )
    fallback_models: dict[str, UsageBucket] = defaultdict(UsageBucket)
    fallback_day_models: dict[str, dict[str, UsageBucket]] = defaultdict(
        lambda: defaultdict(UsageBucket)
    )
    primary_first_input: int | None = None
    fallback_first_input: int | None = None

    day_turn_counts: Counter[str] = Counter()
    day_tool_counts: Counter[str] = Counter()
    day_tool_failures: Counter[str] = Counter()
    day_active_ms: defaultdict[str, float] = defaultdict(float)

    shutdown_snapshot: dict[str, Any] | None = None
    shutdown_ts: datetime | None = None

    # Bounded footprint samples
    tool_token_counts: list[int] = []
    available_tool_counts: list[int] = []
    system_token_snapshots: list[int] = []
    tool_def_token_snapshots: list[int] = []
    footprint_samples_capped = False
    tool_baseline_count: int | None = None

    # Lifetime and per-day guidance ingestion
    instruction_updates: dict[str, dict[str, Any]] = {}
    skills_invoked: dict[str, dict[str, Any]] = {}
    guidance_files_read: dict[str, dict[str, Any]] = {}
    day_guidance: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(
        _new_guidance_day
    )

    user_message_count = 0
    turn_start_count = 0
    turn_end_count = 0
    open_turns: dict[str, datetime] = {}
    active_turn_duration_ms = 0.0
    last_event_type = ""

    pending_tools: dict[str, tuple[str, datetime | None, str | None, str, str]] = {}
    tool_stats: dict[str, dict[str, Any]] = {}
    duration_samples_capped = False
    parse_errors = 0
    last_failed_tool_fp = ""
    current_failed_fp_streak = 0
    max_identical_tool_retry_streak = 0
    retry_streak_tools: Counter[str] = Counter()

    pending_subagents: dict[str, dict[str, Any]] = {}
    subagent_by_type: dict[str, dict[str, Any]] = {}
    subagents_started = 0
    subagents_completed = 0
    subagents_failed = 0
    subagent_total_tokens = 0
    subagent_total_tool_calls = 0
    subagent_total_duration_ms = 0.0

    compactions = 0
    compaction_tokens_removed = 0
    context_rollovers = 0
    task_complete_count = 0
    entered_autopilot = False
    event_count = 0
    behavior = BehaviorAccumulator()

    def _add_to_store(
        m_store: dict[str, UsageBucket],
        dm_store: dict[str, dict[str, UsageBucket]],
        *,
        ts: datetime | None,
        model: str,
        uncached_input: int,
        input_total: int,
        cache_read: int,
        cache_write: int,
        output: int,
        reasoning: int,
        nano_aiu: int,
        multiplier: float,
        duration_ms: float,
        ttft_ms: float | None = None,
        is_subagent: bool = False,
        calls: int = 1,
    ) -> None:
        m = model or "unknown"
        d_key = day_for_dt(ts or first_ts, tz)
        for target_bucket in (m_store[m], dm_store[d_key][m]):
            target_bucket.add(
                uncached_input=uncached_input,
                input_total=input_total,
                cache_read=cache_read,
                cache_write=cache_write,
                output=output,
                reasoning=reasoning,
                nano_aiu=nano_aiu,
                multiplier=multiplier,
                duration_ms=duration_ms,
                ttft_ms=ttft_ms,
                is_subagent=is_subagent,
                calls=calls,
            )

    def _ensure_tool_entry(name: str) -> dict[str, Any]:
        entry = tool_stats.get(name)
        if entry is None:
            entry = {
                "calls": 0,
                "failures": 0,
                "duration_sum_ms": 0.0,
                "duration_max_ms": None,
                "durations_ms": [],
                "result_tokens": 0,
                "current_fail_streak": 0,
                "max_consecutive_failures": 0,
                "errors": Counter(),
            }
            tool_stats[name] = entry
        return entry

    for raw_line in prepared.iter_lines():
        line = raw_line.strip()
        if not line:
            continue
        if not raw_line.endswith("\n"):
            parse_errors += 1
        if _TRACKED_EVENT_FAST_RE.search(line) is None:
            event_count += 1
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if not isinstance(event, dict):
            parse_errors += 1
            continue
        event_count += 1
        etype = event.get("type")
        if not isinstance(etype, str):
            continue
        last_event_type = etype
        if etype not in _TRACKED_EVENT_TYPES:
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        ts = parse_iso_timestamp(event.get("timestamp"))
        if ts is not None:
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts
        day = day_for_dt(ts or first_ts, tz)

        if etype == "session.start":
            if data.get("sessionId"):
                session_id = str(data["sessionId"])
            copilot_version = str(data.get("copilotVersion") or copilot_version)
            selected_model = str(
                data.get("selectedModel") or data.get("model") or selected_model
            )
            reasoning_effort = str(data.get("reasoningEffort") or reasoning_effort)
            context_tier = str(data.get("contextTier") or context_tier)
            start_dt = parse_iso_timestamp(data.get("startTime"))
            if start_dt is not None and (first_ts is None or start_dt < first_ts):
                first_ts = start_dt
            ctx = data.get("context")
            if isinstance(ctx, dict):
                cwd = str(ctx.get("cwd") or cwd)
                git_root = str(ctx.get("gitRoot") or git_root)
                branch = str(ctx.get("branch") or branch)
                repository = str(ctx.get("repository") or repository)

        elif etype == "session.title_changed":
            title = data.get("title")
            if isinstance(title, str) and title.strip() and not raw_summary:
                raw_summary = title.strip()

        elif etype == "session.mode_changed":
            behavior.on_mode_changed(data)
            if "autopilot" in str(data.get("newMode") or "").lower():
                entered_autopilot = True

        elif etype == "session.model_change":
            if not data.get("parentToolCallId") and not data.get("agentId"):
                behavior.on_model_change(data)
                if data.get("newModel"):
                    selected_model = str(data["newModel"])
                if data.get("reasoningEffort"):
                    reasoning_effort = str(data["reasoningEffort"])

        elif etype == "session.task_complete":
            task_complete_count += 1
            behavior.on_task_complete(data)

        elif etype == "session.usage_checkpoint":
            behavior.on_usage_checkpoint(data)

        elif etype == "session.warning":
            behavior.on_warning(data)

        elif etype == "session.error":
            behavior.on_error(data)

        elif etype == "session.schedule_created":
            behavior.on_schedule_created(data)

        elif etype == "session.schedule_cancelled":
            behavior.on_schedule_cancelled(data)

        elif etype == "human_response.recorded":
            behavior.on_human_response(data)

        elif etype == "assistant.message":
            behavior.on_assistant_message(data)

        elif etype == "session.tool_baseline":
            tools_list = data.get("tools")
            if isinstance(tools_list, list):
                tool_baseline_count = len(tools_list)

        elif etype == "user.message":
            user_message_count += 1
            last_failed_tool_fp = ""
            current_failed_fp_streak = 0
            behavior.on_user_message(data, ts)

        elif etype == "assistant.turn_start":
            behavior.on_turn_start(data)
            if not data.get("parentToolCallId"):
                turn_start_count += 1
                day_turn_counts[day] += 1
                if "autopilot" in str(data.get("agentMode") or "").lower():
                    entered_autopilot = True
                tid = str(data.get("turnId") or f"idx-{turn_start_count}")
                if ts is not None:
                    open_turns[tid] = ts

        elif etype == "assistant.turn_end":
            if not data.get("parentToolCallId"):
                turn_end_count += 1
                tid = str(data.get("turnId") or f"idx-{turn_start_count}")
                started = open_turns.pop(tid, None)
                if started is not None and ts is not None:
                    for slice_day, slice_ms in split_duration_by_day(
                        started, ts, tz, max_ms=float(_MAX_SINGLE_TURN_MS)
                    ):
                        active_turn_duration_ms += slice_ms
                        day_active_ms[slice_day] += slice_ms

        elif etype == "session.usage_record":
            usage = data.get("usage")
            if not isinstance(usage, dict):
                continue
            accounting = usage.get("accounting")
            uid = (
                accounting.get("usageId")
                if isinstance(accounting, dict) and accounting.get("usageId")
                else event.get("id")
            )
            if isinstance(uid, str) and uid:
                if uid in seen_primary_ids:
                    continue
                if len(seen_primary_ids) < _MAX_DEDUP_IDS:
                    seen_primary_ids.add(uid)
                else:
                    dedup_capped = True
            u_in, in_tot, cr, cw, out_t, reas = extract_token_split(usage)
            is_sub = bool(usage.get("parentToolCallId") or usage.get("agentId"))
            if primary_first_input is None and not is_sub and in_tot > 0:
                primary_first_input = in_tot
            ttft = usage.get("timeToFirstTokenMs")
            usage_model = str(usage.get("model") or selected_model or "unknown")
            behavior.on_usage_call(
                stream="primary",
                model=usage_model,
                cache_read=cr,
                cache_write=cw,
                ts=ts,
                is_subagent=is_sub,
                raw_usage=usage,
            )
            _add_to_store(
                primary_models,
                primary_day_models,
                ts=ts,
                model=usage_model,
                uncached_input=u_in,
                input_total=in_tot,
                cache_read=cr,
                cache_write=cw,
                output=out_t,
                reasoning=reas,
                nano_aiu=extract_nano_aiu(usage),
                multiplier=safe_float(usage.get("cost")),
                duration_ms=safe_float(usage.get("duration")),
                ttft_ms=safe_float(ttft) if ttft is not None else None,
                is_subagent=is_sub,
            )
            if not is_sub:
                ttc = usage.get("toolTokenCount")
                if isinstance(ttc, int) and ttc >= 0:
                    if len(tool_token_counts) < _MAX_FOOTPRINT_SAMPLES:
                        tool_token_counts.append(ttc)
                    else:
                        footprint_samples_capped = True
                atc = usage.get("availableToolCount")
                if isinstance(atc, int) and atc >= 0:
                    if len(available_tool_counts) < _MAX_FOOTPRINT_SAMPLES:
                        available_tool_counts.append(atc)
                    else:
                        footprint_samples_capped = True

        elif etype == "assistant.usage":
            ev_id = event.get("id")
            if isinstance(ev_id, str) and ev_id:
                if ev_id in seen_fallback_ids:
                    continue
                if len(seen_fallback_ids) < _MAX_DEDUP_IDS:
                    seen_fallback_ids.add(ev_id)
                else:
                    dedup_capped = True
            u_in, in_tot, cr, cw, out_t, reas = extract_token_split(data)
            is_sub = bool(data.get("parentToolCallId") or data.get("agentId"))
            if fallback_first_input is None and not is_sub and in_tot > 0:
                fallback_first_input = in_tot
            fb_model = str(data.get("model") or selected_model or "unknown")
            behavior.on_usage_call(
                stream="fallback",
                model=fb_model,
                cache_read=cr,
                cache_write=cw,
                ts=ts,
                is_subagent=is_sub,
                raw_usage=data,
            )
            _add_to_store(
                fallback_models,
                fallback_day_models,
                ts=ts,
                model=fb_model,
                uncached_input=u_in,
                input_total=in_tot,
                cache_read=cr,
                cache_write=cw,
                output=out_t,
                reasoning=reas,
                nano_aiu=extract_nano_aiu(data),
                multiplier=safe_float(data.get("cost")),
                duration_ms=safe_float(data.get("duration")),
                is_subagent=is_sub,
            )

        elif etype == "session.compaction_complete":
            if data.get("success") is not False:
                compactions += 1
                compaction_tokens_removed += safe_int(data.get("tokensRemoved"))
                behavior.on_compaction_or_rollover()
            sys_tok = data.get("systemTokens")
            if isinstance(sys_tok, int) and sys_tok > 0:
                if len(system_token_snapshots) < _MAX_FOOTPRINT_SAMPLES:
                    system_token_snapshots.append(sys_tok)
                else:
                    footprint_samples_capped = True
            tdef_tok = data.get("toolDefinitionsTokens")
            if isinstance(tdef_tok, int) and tdef_tok > 0:
                if len(tool_def_token_snapshots) < _MAX_FOOTPRINT_SAMPLES:
                    tool_def_token_snapshots.append(tdef_tok)
                else:
                    footprint_samples_capped = True

        elif etype == "session.context_cleared":
            context_rollovers += 1
            behavior.on_compaction_or_rollover()

        elif etype == "instruction.update":
            behavior.on_prompt_rewrite()
            name = str(data.get("name") or "unnamed")
            content = data.get("content")
            chars = len(content) if isinstance(content, str) else 0
            for target_map in (
                instruction_updates,
                day_guidance[day]["instruction_updates"],
            ):
                entry = target_map.setdefault(
                    name,
                    {
                        "name": name,
                        "authority": str(data.get("authority") or "unknown"),
                        "lifetime": str(data.get("lifetime") or "unknown"),
                        "count": 0,
                        "total_chars": 0,
                    },
                )
                entry["count"] += 1
                entry["total_chars"] += chars

        elif etype in ("skill.invoked", "skill.invoked_ref"):
            behavior.on_prompt_rewrite()
            sname = str(data.get("name") or data.get("skillName") or "unnamed")
            plugin = str(data.get("pluginName") or "")
            key = f"{plugin}:{sname}" if plugin else sname
            content = data.get("content")
            chars = (
                len(content)
                if isinstance(content, str)
                else safe_int(data.get("contentLength") or data.get("bytes"))
            )
            for target_map in (skills_invoked, day_guidance[day]["skills_invoked"]):
                entry = target_map.setdefault(
                    key,
                    {
                        "skill": sname,
                        "plugin": plugin or None,
                        "source": str(data.get("source") or "unknown"),
                        "invocations": 0,
                        "total_chars": 0,
                    },
                )
                entry["invocations"] += 1
                entry["total_chars"] += chars

        elif etype == "tool.execution_start":
            call_id = str(data.get("toolCallId") or "")
            tname = str(data.get("toolName") or "unknown")
            targs = data.get("arguments")
            behavior.on_tool_start(tname, targs, call_id=call_id)
            gpath: str | None = None
            if tname in _READ_TOOL_NAMES and isinstance(targs, dict):
                raw_p = targs.get("path") or targs.get("file_path") or targs.get("file")
                if isinstance(raw_p, str):
                    gpath = classify_guidance_path(raw_p)
            fp = args_fingerprint(tname, targs)
            if call_id:
                pending_tools[call_id] = (tname, ts, gpath, day, fp)

        elif etype == "tool.execution_complete":
            call_id = str(data.get("toolCallId") or "")
            started_info = pending_tools.pop(call_id, None)
            tname = started_info[0] if started_info else str(data.get("toolName") or "unknown")
            started_ts = started_info[1] if started_info else None
            gpath = started_info[2] if started_info else None
            tool_day = started_info[3] if started_info else day
            tool_fp = started_info[4] if started_info else args_fingerprint(tname, None)
            success = data.get("success", True) is not False

            entry = _ensure_tool_entry(tname)
            entry["calls"] += 1
            day_tool_counts[tool_day] += 1
            if started_ts is not None and ts is not None:
                dur_ms = max(0.0, (ts - started_ts).total_seconds() * 1000.0)
                entry["duration_sum_ms"] += dur_ms
                cur_max = entry["duration_max_ms"]
                entry["duration_max_ms"] = dur_ms if cur_max is None else max(cur_max, dur_ms)
                if len(entry["durations_ms"]) < _MAX_DURATION_SAMPLES:
                    entry["durations_ms"].append(dur_ms)
                else:
                    duration_samples_capped = True

            telemetry = data.get("toolTelemetry")
            metrics = telemetry.get("metrics") if isinstance(telemetry, dict) else None
            rtok = (
                safe_int(metrics.get("result_token_count"))
                if isinstance(metrics, dict) and metrics.get("result_token_count")
                else 0
            )
            result_obj = data.get("result")
            result_text = (
                result_obj.get("content", "")
                if isinstance(result_obj, dict)
                else (str(result_obj) if result_obj is not None else "")
            )
            if rtok == 0 and isinstance(result_text, str) and result_text:
                rtok = max(1, len(result_text) // 4)
            entry["result_tokens"] += rtok

            err_msg = ""
            if not success:
                entry["failures"] += 1
                day_tool_failures[tool_day] += 1
                entry["current_fail_streak"] += 1
                if entry["current_fail_streak"] > entry["max_consecutive_failures"]:
                    entry["max_consecutive_failures"] = entry["current_fail_streak"]
                if tool_fp == last_failed_tool_fp:
                    current_failed_fp_streak += 1
                else:
                    last_failed_tool_fp = tool_fp
                    current_failed_fp_streak = 1
                if current_failed_fp_streak > max_identical_tool_retry_streak:
                    max_identical_tool_retry_streak = current_failed_fp_streak
                if current_failed_fp_streak == _RETRY_STREAK_MIN:
                    retry_streak_tools[tname] += 1
                err_obj = data.get("error")
                raw_err = (
                    err_obj.get("message")
                    if isinstance(err_obj, dict) and err_obj.get("message")
                    else (err_obj if err_obj else result_text)
                )
                err_msg = str(raw_err) if raw_err is not None else ""
                entry["errors"][error_signature(err_msg)] += 1
            else:
                entry["current_fail_streak"] = 0
                last_failed_tool_fp = ""
                current_failed_fp_streak = 0

            behavior.on_tool_complete(
                tname,
                data,
                success=success,
                error_text=str(err_msg) if not success else "",
                call_id=call_id,
            )

            if gpath is not None and success:
                for target_map in (
                    guidance_files_read,
                    day_guidance[tool_day]["guidance_files_read"],
                ):
                    g_entry = target_map.setdefault(
                        gpath, {"path": gpath, "reads": 0, "est_tokens": 0}
                    )
                    g_entry["reads"] += 1
                    g_entry["est_tokens"] += rtok

        elif etype == "subagent.started":
            subagents_started += 1
            cid = str(data.get("toolCallId") or f"sub-{subagents_started}")
            atype = str(data.get("agentType") or data.get("agentName") or "unknown")
            smodel = str(data.get("model") or selected_model or "unknown")
            pending_subagents[cid] = {"agent_type": atype, "model": smodel}
            bucket = subagent_by_type.setdefault(
                atype,
                {
                    "agent_type": atype,
                    "started": 0,
                    "completed": 0,
                    "failed": 0,
                    "total_tokens": 0,
                    "total_tool_calls": 0,
                    "total_duration_ms": 0.0,
                },
            )
            bucket["started"] += 1

        elif etype == "subagent.completed":
            subagents_completed += 1
            cid = str(data.get("toolCallId") or "")
            info = pending_subagents.pop(cid, None)
            atype = info["agent_type"] if info else str(data.get("agentName") or "unknown")
            stoks = safe_int(data.get("totalTokens"))
            stools = safe_int(data.get("totalToolCalls"))
            sdur = safe_float(data.get("durationMs"))
            subagent_total_tokens += stoks
            subagent_total_tool_calls += stools
            subagent_total_duration_ms += sdur
            bucket = subagent_by_type.setdefault(
                atype,
                {
                    "agent_type": atype,
                    "started": 0,
                    "completed": 0,
                    "failed": 0,
                    "total_tokens": 0,
                    "total_tool_calls": 0,
                    "total_duration_ms": 0.0,
                },
            )
            bucket["completed"] += 1
            bucket["total_tokens"] += stoks
            bucket["total_tool_calls"] += stools
            bucket["total_duration_ms"] += sdur

        elif etype == "subagent.failed":
            subagents_failed += 1
            cid = str(data.get("toolCallId") or "")
            info = pending_subagents.pop(cid, None)
            atype = info["agent_type"] if info else str(
                data.get("agentType") or data.get("agentName") or "unknown"
            )
            bucket = subagent_by_type.setdefault(
                atype,
                {
                    "agent_type": atype,
                    "started": 0,
                    "completed": 0,
                    "failed": 0,
                    "total_tokens": 0,
                    "total_tool_calls": 0,
                    "total_duration_ms": 0.0,
                },
            )
            bucket["failed"] += 1

        elif etype == "session.shutdown":
            behavior.on_shutdown(data)
            snap = data.get("accountingSnapshot")
            if isinstance(snap, dict):
                shutdown_snapshot = snap
                shutdown_ts = ts

    # Choose the single preferred accounting source after scanning (never mix).
    first_turn_input_tokens: int | None = None
    if primary_models:
        accounting_source = "transcript-usage-record"
        model_buckets = primary_models
        day_model_buckets = primary_day_models
        first_turn_input_tokens = primary_first_input
    elif fallback_models:
        accounting_source = "transcript-assistant-usage"
        model_buckets = fallback_models
        day_model_buckets = fallback_day_models
        first_turn_input_tokens = fallback_first_input
    else:
        accounting_source = "none"
        model_buckets = defaultdict(UsageBucket)
        day_model_buckets = defaultdict(lambda: defaultdict(UsageBucket))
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
                _add_to_store(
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
                    _add_to_store(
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

    wall_duration_ms = (
        max(0.0, (last_ts - first_ts).total_seconds() * 1000.0)
        if first_ts is not None and last_ts is not None
        else 0.0
    )
    models_out, totals_dict = finalize_model_map(
        model_buckets, rate_card=rate_card, active_duration_ms=active_turn_duration_ms or None
    )

    all_days = sorted(
        set(day_model_buckets)
        | set(day_turn_counts)
        | set(day_tool_counts)
        | set(day_active_ms)
        | set(day_guidance)
    )
    by_day_out: dict[str, dict[str, Any]] = {}
    for d in all_days:
        d_models, d_totals = finalize_model_map(
            day_model_buckets.get(d, {}),
            rate_card=rate_card,
            active_duration_ms=day_active_ms.get(d) or None,
        )
        dg = day_guidance.get(d) or _new_guidance_day()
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

    inst_list, skills_list, files_list, total_guidance_est = finalize_guidance_lists(
        instruction_updates, skills_invoked, guidance_files_read
    )
    guidance_out = {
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

    # Reconcile origin.json captured during single-pass canonical TAR streaming.
    origin = prepared.origin
    effective_machine = machine or origin.get("machine") or origin.get("host") or "unknown"

    uncompleted_subagents = max(0, subagents_started - subagents_completed)
    orphaned_subagents = len(pending_subagents)
    unclosed_turns = max(0, turn_start_count - turn_end_count)
    ended_mid_turn = last_event_type in (
        "assistant.turn_start",
        "tool.execution_start",
        "user.message",
    )
    unfinished_autopilot = entered_autopilot and task_complete_count == 0
    behavior_out = behavior.finalize(
        accounting_source=accounting_source,
        assistant_turns=turn_start_count,
        total_tokens=int(totals_dict.get("total_tokens") or 0),
        cost_usd=totals_dict.get("cost_usd"),
        failed_subagent_count=subagents_failed,
        orphaned_subagent_count=orphaned_subagents,
        unclosed_tool_calls=len(pending_tools),
        unclosed_turns=unclosed_turns,
        ended_mid_turn=ended_mid_turn,
        unfinished_autopilot=unfinished_autopilot,
    )
    exported_summary = redact(raw_summary) if (include_summaries and raw_summary) else None
    chain_status = prepared.chain_status_sink[-1] if prepared.chain_status_sink else None
    provenance = build_session_provenance(
        ref, accounting_source=accounting_source, source_layout=source_layout,
        venue_kind=venue_kind, chain_status=chain_status, wrapper_prefix=prepared.wrapper_prefix,
    )
    journal_capped = bool(
        chain_status
        and (
            chain_status.limit_exceeded
            or chain_status.prefix_unclassified
            or chain_status.body_oversized
        )
    )
    journal_broken = bool(
        chain_status
        and (
            chain_status.segment_count == 0
            or chain_status.missing_predecessor
            or chain_status.invalid_predecessor
        )
    )

    return {
        "schema": SESSION_ANALYTICS_SCHEMA,
        "version": SESSION_ANALYTICS_VERSION,
        "session_id": session_id,
        "source_kind": ref.kind,
        "machine": str(effective_machine),
        "repository": extract_repo_name(repository, origin, git_root, cwd),
        "branch": branch or None,
        "worktree_id": extract_worktree_id(cwd, git_root, branch),
        "summary": exported_summary,
        "copilot_version": copilot_version or None,
        "selected_model": selected_model or None,
        "reasoning_effort": reasoning_effort or None,
        "context_tier": context_tier or None,
        "started_at": first_ts.strftime("%Y-%m-%dT%H:%M:%SZ") if first_ts else None,
        "ended_at": last_ts.strftime("%Y-%m-%dT%H:%M:%SZ") if last_ts else None,
        "start_day": day_for_dt(first_ts, tz),
        "timezone": tz_name or "UTC",
        "accounting_source": accounting_source,
        "provenance": provenance,
        "event_count": event_count,
        "limits": {
            "complete": not (
                dedup_capped or duration_samples_capped or footprint_samples_capped
                or journal_capped or journal_broken or parse_errors > 0
            ),
            "parse_errors": parse_errors,
            "dedup_capped": dedup_capped,
            "duration_samples_capped": duration_samples_capped,
            "footprint_samples_capped": footprint_samples_capped,
            "journal_capped": journal_capped,
        },
        "turns": {
            "user_messages": user_message_count,
            "assistant_turns": turn_start_count,
            "completed_turns": turn_end_count,
            "wall_duration_ms": round(wall_duration_ms, 2),
            "active_duration_ms": round(active_turn_duration_ms, 2),
            "api_duration_ms": round(totals_dict["api_duration_ms"], 2),
            "tool_duration_ms": round(total_tool_duration_ms, 2),
        },
        "usage": {"totals": totals_dict, "by_model": models_out},
        "by_day": by_day_out,
        "guidance": guidance_out,
        "tools": {
            "total_calls": total_tool_calls,
            "total_failures": total_tool_failures,
            "failure_rate": (
                round(total_tool_failures / total_tool_calls, 4)
                if total_tool_calls > 0
                else 0.0
            ),
            "total_duration_ms": round(total_tool_duration_ms, 2),
            "total_result_tokens": total_tool_result_tokens,
            "by_tool": tools_out,
        },
        "subagents": {
            "started": subagents_started,
            "completed": subagents_completed,
            "failed": subagents_failed,
            "orphaned": orphaned_subagents,
            "uncompleted": uncompleted_subagents,
            "total_tokens": subagent_total_tokens,
            "total_tool_calls": subagent_total_tool_calls,
            "total_duration_ms": round(subagent_total_duration_ms, 2),
            "by_type": sorted(
                subagent_by_type.values(),
                key=lambda x: (-x["total_tokens"], -x["started"], x["agent_type"]),
            ),
        },
        "health": {
            "compactions": compactions,
            "compaction_tokens_removed": compaction_tokens_removed,
            "context_rollovers": context_rollovers,
            "max_identical_tool_retry_streak": max_identical_tool_retry_streak,
            "retry_streak_tools": dict(retry_streak_tools),
            "uncompleted_subagents": uncompleted_subagents,
            "failed_subagents": subagents_failed,
            "orphaned_subagents": orphaned_subagents,
            "unclosed_turns": unclosed_turns,
            "ended_mid_turn": ended_mid_turn,
            "entered_autopilot": entered_autopilot,
            "task_complete_count": task_complete_count,
            "unfinished_autopilot": unfinished_autopilot,
            "likely_stuck": bool(
                max_identical_tool_retry_streak >= 5
                or uncompleted_subagents > 0
                or unfinished_autopilot
            ),
        },
        "behavior": behavior_out,
    }
