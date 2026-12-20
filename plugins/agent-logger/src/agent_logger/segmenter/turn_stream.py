"""Lazy turn iteration over a Copilot session's ``events.jsonl``.

:class:`TurnStream` reads the transcript one line at a time and yields each
conversation turn once it is complete, so memory stays bounded by a single
turn rather than by the transcript size. :func:`parse_events` materializes the
same turns for callers that need them all at once.

:mod:`agent_logger.segmenter.collate` re-exports these names for existing
callers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_logger.journal_chain import iter_session_history
from agent_logger.secret_patterns import REDACTION_MARKER, is_sensitive_key, redact, redact_sync_text

DEFAULT_PROFILE = "log"
VALID_PROFILES = ("log", "analysis")

# Event types to skip entirely — no useful log content
SKIP_EVENT_TYPES = {
    "hook.start",
    "hook.end",
}

# Tool calls that are noise for logging purposes
SKIP_TOOL_NAMES = {
    "report_intent",
}

_ANALYSIS_MARKER_TYPES = frozenset({
    "skill.invoked",
    "instruction.update",
    "session.compaction_start",
    "session.compaction_complete",
    "session.context_cleared",
})

_SUBAGENT_EVENT_TYPES = frozenset({
    "subagent.started",
    "subagent.completed",
    "subagent.failed",
})


def validate_profile(profile: str) -> str:
    """Validate and return a digest profile name."""
    if profile not in VALID_PROFILES:
        valid = ", ".join(VALID_PROFILES)
        raise ValueError(f"Unknown digest profile {profile!r}; expected one of: {valid}")
    return profile


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _ms_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(round(value)) if value >= 0 else None
    return None


def _parse_iso_ms(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.timestamp() * 1000.0
    except Exception:
        return None


def _duration_ms(start_ts: str | None, end_ts: str | None) -> int | None:
    start_ms = _parse_iso_ms(start_ts)
    end_ms = _parse_iso_ms(end_ts)
    if start_ms is None or end_ms is None or end_ms < start_ms:
        return None
    return int(round(end_ms - start_ms))


def _extract_usage_record(evt_type: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized usage fields from ``session.usage_record`` or ``assistant.usage``."""
    raw = data.get("usage") if evt_type == "session.usage_record" else data
    if not isinstance(raw, dict):
        return None

    model = raw.get("model")
    model_str = model if isinstance(model, str) and model else None
    api_call_id = raw.get("apiCallId") or raw.get("providerCallId")
    api_call_id_str = api_call_id if isinstance(api_call_id, str) and api_call_id else None

    duration_raw = raw.get("duration")
    if duration_raw is None:
        duration_raw = raw.get("durationMs")
    if duration_raw is None:
        duration_raw = raw.get("apiMs")

    meter = raw.get("copilotUsage")
    nano_raw = meter.get("totalNanoAiu") if isinstance(meter, dict) else None
    if nano_raw is None:
        nano_raw = raw.get("totalNanoAiu")
    if nano_raw is None:
        nano_raw = raw.get("nanoAiu")

    parent_tc = raw.get("parentToolCallId")
    agent_id = raw.get("agentId")

    return {
        "model": model_str,
        "api_call_id": api_call_id_str,
        "parent_tool_call_id": parent_tc if isinstance(parent_tc, str) and parent_tc else None,
        "agent_id": agent_id if isinstance(agent_id, str) and agent_id else None,
        "input_tokens": _int_or_none(raw.get("inputTokens")),
        "output_tokens": _int_or_none(raw.get("outputTokens")),
        "cache_read_tokens": _int_or_none(raw.get("cacheReadTokens")),
        "cache_write_tokens": _int_or_none(raw.get("cacheWriteTokens")),
        "reasoning_tokens": _int_or_none(raw.get("reasoningTokens")),
        "api_ms": _ms_or_none(duration_raw),
        "nano_aiu": _int_or_none(nano_raw),
    }


_USAGE_SUM_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "api_ms",
    "nano_aiu",
)

_MAX_INFLIGHT_TOOL_STARTS = 4096
_MAX_SEEN_API_CALLS = 10_000
_MAX_LATE_TURN_DELTAS = 1_000


def _redact_analysis_text(text: str) -> str:
    """Redact both log patterns and quoted/JSON credential shapes for analysis output."""
    synced, _ = redact_sync_text(text)
    return redact(synced)


def _redact_value(value: Any) -> Any:
    """Recursively redact secret strings and sensitive object keys before serialization."""
    if isinstance(value, str):
        return _redact_analysis_text(value)
    if isinstance(value, dict):
        return {
            k: (REDACTION_MARKER if isinstance(k, str) and is_sensitive_key(k) else _redact_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    return value


class _AnalysisTurns(list):  # type: ignore[type-arg]
    """``list`` of analysis turns carrying pre-turn metadata and timestamp bounds."""

    def __init__(self, turns: list[dict[str, Any]], meta: dict[str, Any]) -> None:
        super().__init__(turns)
        self.pre_turn_markers = meta["pre_turn_markers"]
        self.pre_turn_subagents = meta["pre_turn_subagents"]
        self.pre_turn_usage = meta["pre_turn_usage"]
        self.late_usage_delta = meta["late_usage_delta"]
        self.late_model_deltas = meta["late_model_deltas"]
        self.late_turn_deltas = meta["late_turn_deltas"]
        self.late_usage_reconciliations = meta["late_usage_reconciliations"]
        self.usage_dedup_evictions = meta["usage_dedup_evictions"]
        self.first_timestamp = meta["first_timestamp"]
        self.last_timestamp = meta["last_timestamp"]


def _empty_usage_bucket() -> dict[str, Any]:
    return {
        "api_calls": 0,
        **{f: None for f in _USAGE_SUM_FIELDS},
        "measured_calls": {f: 0 for f in _USAGE_SUM_FIELDS},
        "conflicts": 0,
    }


def _add_to_usage_bucket(bucket: dict[str, Any], rec: dict[str, Any]) -> None:
    bucket["api_calls"] += 1
    bucket["conflicts"] += rec.get("_conflicts", 0)
    measured = bucket["measured_calls"]
    for field in _USAGE_SUM_FIELDS:
        val = rec.get(field)
        if val is not None:
            bucket[field] = (bucket[field] or 0) + val
            measured[field] += 1


def _merge_usage_bucket(dest: dict[str, Any], src: dict[str, Any]) -> None:
    dest["api_calls"] += src.get("api_calls", 0)
    dest["conflicts"] += src.get("conflicts", 0)
    src_measured = src.get("measured_calls") or {}
    dest_measured = dest["measured_calls"]
    for field in _USAGE_SUM_FIELDS:
        val = src.get(field)
        if val is not None:
            dest[field] = (dest[field] or 0) + val
        mcount = src_measured.get(field)
        if mcount is not None:
            dest_measured[field] += mcount
        elif val is not None:
            dest_measured[field] += src.get("api_calls", 1)


def _apply_delta_to_bucket(bucket: dict[str, Any], delta: dict[str, Any], *, add_call: bool = False) -> None:
    if add_call:
        bucket["api_calls"] += 1
    bucket["conflicts"] += delta.get("_conflicts", 0)
    measured = bucket["measured_calls"]
    for field in _USAGE_SUM_FIELDS:
        val = delta.get(field)
        if val is not None:
            bucket[field] = (bucket[field] or 0) + val
            measured[field] += 1


def _merge_call_observation(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge complementary observations for the same ``apiCallId``, returning the applied delta."""
    had_model = existing.get("model") is not None
    delta: dict[str, Any] = {"model": existing.get("model"), "_conflicts": 0}
    for key in ("model", "parent_tool_call_id", "agent_id", *_USAGE_SUM_FIELDS):
        new_val = incoming.get(key)
        if new_val is None:
            continue
        old_val = existing.get(key)
        if old_val is None:
            existing[key] = new_val
            delta[key] = new_val
        elif old_val != new_val:
            existing["_conflicts"] = existing.get("_conflicts", 0) + 1
            delta["_conflicts"] += 1
    if not had_model and existing.get("model") is not None:
        delta["model"] = existing["model"]
        delta["_model_assigned_record"] = dict(existing)
    return delta


def _fold_late_delta(
    late_total: dict[str, Any],
    late_by_model: dict[str, dict[str, Any]],
    late_by_turn: dict[int, dict[str, Any]],
    delta: dict[str, Any],
    origin_turn: int,
) -> bool:
    """Fold a cross-turn complementary usage delta into bounded buckets.

    Returns True when any field or model attribution actually changed.
    """
    has_field_delta = bool(delta.get("_conflicts")) or any(
        delta.get(f) is not None for f in _USAGE_SUM_FIELDS
    )
    assigned_rec = delta.get("_model_assigned_record")
    if not has_field_delta and assigned_rec is None:
        return False
    if has_field_delta:
        _apply_delta_to_bucket(late_total, delta, add_call=False)
    model = delta.get("model")
    if model:
        if assigned_rec is not None:
            _add_to_usage_bucket(late_by_model.setdefault(model, _empty_usage_bucket()), assigned_rec)
        elif has_field_delta:
            _apply_delta_to_bucket(late_by_model.setdefault(model, _empty_usage_bucket()), delta, add_call=False)
    if origin_turn > 0 and (origin_turn in late_by_turn or len(late_by_turn) < _MAX_LATE_TURN_DELTAS):
        tb = late_by_turn.get(origin_turn)
        if tb is None:
            tb = _empty_usage_bucket()
            tb["models"] = []
            late_by_turn[origin_turn] = tb
        if has_field_delta:
            _apply_delta_to_bucket(tb, delta, add_call=False)
        if model and model not in tb["models"]:
            tb["models"].append(model)
    return True


def _record_call_observation(
    calls: list[dict[str, Any]],
    active_by_id: dict[str, dict[str, Any]],
    pre_by_id: dict[str, dict[str, Any]],
    session_by_id: dict[str, dict[str, Any]],
    late_total: dict[str, Any],
    late_by_model: dict[str, dict[str, Any]],
    late_by_turn: dict[int, dict[str, Any]],
    rec: dict[str, Any],
    origin_turn: int,
    *,
    max_seen_ids: int | None = None,
) -> tuple[bool, bool]:
    """Record one usage observation; return ``(evicted, late_reconciled)``."""
    limit = _MAX_SEEN_API_CALLS if max_seen_ids is None else max_seen_ids
    api_call_id = rec.get("api_call_id")
    if api_call_id and api_call_id in active_by_id:
        _merge_call_observation(active_by_id[api_call_id], rec)
        return False, False
    if api_call_id and api_call_id in pre_by_id:
        _merge_call_observation(pre_by_id[api_call_id], rec)
        return False, False
    if api_call_id and api_call_id in session_by_id:
        existing = session_by_id[api_call_id]
        delta = _merge_call_observation(existing, rec)
        reconciled = _fold_late_delta(
            late_total, late_by_model, late_by_turn, delta, int(existing.get("_origin_turn", 0)),
        )
        return False, reconciled
    entry = dict(rec)
    entry["_origin_turn"] = origin_turn
    calls.append(entry)
    evicted = False
    if api_call_id:
        if len(session_by_id) >= limit:
            session_by_id.pop(next(iter(session_by_id)))
            evicted = True
        active_by_id[api_call_id] = entry
        session_by_id[api_call_id] = entry
    return evicted, False


def _build_usage_from_calls(calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not calls:
        return None
    usage = _empty_usage_bucket()
    models: list[str] = []
    by_model: dict[str, dict[str, Any]] = {}
    for rec in calls:
        _add_to_usage_bucket(usage, rec)
        model = rec.get("model")
        if model:
            if model not in models:
                models.append(model)
            _add_to_usage_bucket(by_model.setdefault(model, _empty_usage_bucket()), rec)
    usage["models"] = models
    usage["by_model"] = by_model
    return usage


def _extract_tool_duration_ms(
    data: dict[str, Any],
    start_ts: str | None,
    end_ts: str | None,
) -> int | None:
    explicit = _ms_or_none(data.get("durationMs"))
    if explicit is not None:
        return explicit
    from_ts = _duration_ms(start_ts, end_ts)
    if from_ts is not None:
        return from_ts
    telemetry = data.get("toolTelemetry")
    metrics = telemetry.get("metrics") if isinstance(telemetry, dict) else None
    if isinstance(metrics, dict):
        ms = _ms_or_none(metrics.get("durationMs"))
        if ms is not None:
            return ms
        for sec_key in ("duration_seconds", "elapsed_seconds"):
            sec = metrics.get(sec_key)
            if not isinstance(sec, bool) and isinstance(sec, (int, float)) and sec >= 0:
                return int(round(sec * 1000.0))
    return None


def _extract_tool_error(data: dict[str, Any], max_len: int) -> str | None:
    err = data.get("error")
    if err is None:
        return None
    redacted_err = _redact_value(err)
    if isinstance(redacted_err, dict):
        msg = redacted_err.get("message") or redacted_err.get("code") or json.dumps(redacted_err, default=str)
        text = str(msg)
    else:
        text = str(redacted_err)
    text = text.strip()
    if not text:
        return None
    return truncate(_redact_analysis_text(text), max_len)


def _extract_subagent_event(
    evt_type: str,
    data: dict[str, Any],
    timestamp: str,
) -> dict[str, Any]:
    parent_tc = data.get("parentToolCallId")
    base: dict[str, Any] = {
        "event": evt_type.split(".", 1)[1],
        "timestamp": timestamp,
        "tool_call_id": str(data.get("toolCallId", "") or ""),
        "parent_tool_call_id": parent_tc if isinstance(parent_tc, str) and parent_tc else None,
        "agent_name": str(data.get("agentName", "") or ""),
        "agent_display_name": str(data.get("agentDisplayName", "") or ""),
        "model": data.get("model") if isinstance(data.get("model"), str) and data.get("model") else None,
    }
    if evt_type == "subagent.started":
        base["agent_type"] = str(data.get("agentType", "") or "")
        exec_mode = data.get("executionMode")
        base["execution_mode"] = exec_mode if isinstance(exec_mode, str) and exec_mode else None
    elif evt_type == "subagent.completed":
        base["duration_ms"] = _ms_or_none(data.get("durationMs"))
        base["total_tokens"] = _int_or_none(data.get("totalTokens"))
        base["total_tool_calls"] = _int_or_none(data.get("totalToolCalls"))
        base["cancelled"] = bool(data.get("cancelled", False))
    elif evt_type == "subagent.failed":
        base["duration_ms"] = _ms_or_none(data.get("durationMs"))
        base["error"] = _extract_tool_error(data, 200)
    return base


def _extract_marker_event(
    evt_type: str,
    data: dict[str, Any],
    timestamp: str,
) -> dict[str, Any]:
    if evt_type == "skill.invoked":
        return {
            "type": evt_type,
            "timestamp": timestamp,
            "name": str(data.get("name", "") or ""),
            "plugin_name": data.get("pluginName") or None,
            "source": data.get("source") or None,
            "trigger": data.get("trigger") or None,
            "model": data.get("model") or None,
        }
    if evt_type == "instruction.update":
        content = data.get("content", "")
        return {
            "type": evt_type,
            "timestamp": timestamp,
            "name": data.get("name") or None,
            "authority": data.get("authority") or None,
            "boundary": data.get("boundary") or None,
            "lifetime": data.get("lifetime") or None,
            "content_chars": len(content) if isinstance(content, str) else 0,
        }
    if evt_type == "session.compaction_start":
        return {
            "type": evt_type,
            "timestamp": timestamp,
            "attempt_id": data.get("compactionAttemptId") or None,
            "trigger": data.get("trigger") or None,
            "model": data.get("model") or None,
            "current_tokens": _int_or_none(data.get("currentTokens")),
            "token_limit": _int_or_none(data.get("tokenLimit")),
        }
    if evt_type == "session.compaction_complete":
        metrics = data.get("attemptMetrics")
        dur_raw = (
            metrics.get("durationMs")
            if isinstance(metrics, dict) and metrics.get("durationMs") is not None
            else data.get("durationMs")
        )
        return {
            "type": evt_type,
            "timestamp": timestamp,
            "attempt_id": data.get("compactionAttemptId") or None,
            "success": data.get("success") if isinstance(data.get("success"), bool) else None,
            "outcome": data.get("outcome") or None,
            "trigger": data.get("trigger") or None,
            "pre_tokens": _int_or_none(data.get("preCompactionTokens")),
            "post_tokens": _int_or_none(data.get("postCompactionTokens")),
            "tokens_removed": _int_or_none(data.get("tokensRemoved")),
            "messages_removed": _int_or_none(data.get("messagesRemoved")),
            "token_limit": _int_or_none(data.get("tokenLimit")),
            "checkpoint_number": _int_or_none(data.get("checkpointNumber")),
            "duration_ms": _ms_or_none(dur_raw),
        }
    # session.context_cleared
    return {
        "type": evt_type,
        "timestamp": timestamp,
        "messages_cleared": _int_or_none(data.get("messagesCleared")),
        "has_initial_message": bool(data.get("initialMessage")),
    }


def truncate(text: str, limit: int) -> str:
    """Truncate to *limit* chars, appending a note if trimmed."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text)} total chars]"


def strip_system_tags(text: str) -> str:
    """Remove <current_datetime>, <reminder>, and similar system wrapper tags."""
    # Remove known system-injected blocks
    text = re.sub(
        r'<current_datetime>.*?</current_datetime>\s*',
        '', text, flags=re.DOTALL,
    )
    text = re.sub(
        r'<reminder>.*?</reminder>\s*',
        '', text, flags=re.DOTALL,
    )
    return text.strip()


class TurnStream:
    """Lazily parse ``events.jsonl`` into turns, one turn at a time.

    Iterating reads the transcript line by line and yields each turn dict once
    it is complete (when the next turn starts, or at the end of the window), so
    neither the raw events nor the earlier turns are retained. Tool results are
    truncated to ``max_tool_output`` as they are attached.

    ``session_start`` is updated in place while iterating; read it after the
    iteration finishes for the final session metadata. ``turn_count`` is the
    number of turns yielded so far. Each iteration re-reads the file.
    """

    def __init__(
        self,
        session_dir: Path,
        cutoff: str | None,
        max_tool_output: int,
        since: str | None = None,
        *,
        profile: str = DEFAULT_PROFILE,
    ) -> None:
        self.events_file = session_dir / "events.jsonl"
        self.cutoff = cutoff
        self.max_tool_output = max_tool_output
        self.since = since
        self.profile = validate_profile(profile)
        self.session_start: dict[str, Any] = {}
        self.pre_turn_markers: list[dict[str, Any]] = []
        self.pre_turn_subagents: list[dict[str, Any]] = []
        self.pre_turn_usage: dict[str, Any] | None = None
        self.late_usage_delta: dict[str, Any] = _empty_usage_bucket()
        self.late_model_deltas: dict[str, dict[str, Any]] = {}
        self.late_turn_deltas: dict[int, dict[str, Any]] = {}
        self.late_usage_reconciliations = 0
        self.usage_dedup_evictions = 0
        self.first_timestamp: str | None = None
        self.last_timestamp: str | None = None
        self.turn_count = 0

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self.session_start.clear()
        self.pre_turn_markers.clear()
        self.pre_turn_subagents.clear()
        self.pre_turn_usage = None
        self.late_usage_delta = _empty_usage_bucket()
        self.late_model_deltas.clear()
        self.late_turn_deltas.clear()
        self.late_usage_reconciliations = 0
        self.usage_dedup_evictions = 0
        self.first_timestamp = None
        self.last_timestamp = None
        self.turn_count = 0
        for turn in self._turns():
            self.turn_count += 1
            yield turn

    def _new_turn(self, user_message: str, timestamp: str) -> dict[str, Any]:
        turn: dict[str, Any] = {
            "user_message": user_message,
            "timestamp": timestamp,
            "assistant_messages": [],
            "tool_calls": [],
        }
        if self.profile == "analysis":
            turn["usage"] = None
            turn["subagents"] = []
            turn["markers"] = []
            turn["late_tool_completions"] = []
        return turn

    def _turns(self) -> Iterator[dict[str, Any]]:
        if not self.events_file.exists():
            return

        since = self.since
        cutoff = self.cutoff
        max_tool_output = self.max_tool_output
        analysis = self.profile == "analysis"
        current_turn: dict[str, Any] | None = None
        current_turn_idx = 0
        tool_starts: dict[str, str] = {}
        inflight_tools: dict[str, dict[str, Any]] = {}
        session_usage_by_id: dict[str, dict[str, Any]] = {}
        pre_usage_calls: list[dict[str, Any]] = []
        pre_usage_by_id: dict[str, dict[str, Any]] = {}
        turn_usage_calls: list[dict[str, Any]] = []
        turn_usage_by_id: dict[str, dict[str, Any]] = {}
        completion_seq = 0
        last_fail_tool: str | None = None
        fail_streak = 0

        for line in iter_session_history(self.events_file.parent):
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue

            evt_type = evt.get("type", "")
            data = evt.get("data", {})
            if not isinstance(data, dict):
                data = {}
            timestamp = evt.get("timestamp", "")

            # Time window checks
            before_since = bool(since and timestamp and timestamp < since)
            if before_since:
                # Still parse session.start for metadata even if before window
                if evt_type != "session.start":
                    continue
            if cutoff and timestamp and timestamp > cutoff:
                break

            if analysis and timestamp and not before_since:
                if self.first_timestamp is None:
                    self.first_timestamp = timestamp
                self.last_timestamp = timestamp

            if evt_type in SKIP_EVENT_TYPES:
                continue

            if evt_type == "session.start":
                self.session_start.clear()
                ctx = data.get("context", {})
                if not isinstance(ctx, dict):
                    ctx = {}
                self.session_start.update({
                    "session_id": data.get("sessionId", ""),
                    "version": data.get("copilotVersion", ""),
                    "start_time": data.get("startTime", ""),
                    "cwd": ctx.get("cwd", ""),
                    "git_root": ctx.get("gitRoot", ""),
                    "branch": ctx.get("branch", ""),
                    "head_commit": ctx.get("headCommit", ""),
                })

            elif evt_type == "user.message":
                # A new turn starts; the previous one can no longer change.
                if current_turn is not None:
                    if analysis:
                        current_turn["usage"] = _build_usage_from_calls(turn_usage_calls)
                    yield current_turn
                turn_usage_calls.clear()
                turn_usage_by_id.clear()
                current_turn_idx += 1
                content = data.get("content", "")
                content = strip_system_tags(content)
                current_turn = self._new_turn(redact(content), timestamp)

            elif evt_type == "assistant.turn_start":
                if current_turn is None:
                    turn_usage_calls.clear()
                    turn_usage_by_id.clear()
                    current_turn_idx += 1
                    current_turn = self._new_turn("", timestamp)

            elif evt_type == "assistant.message":
                if current_turn is None:
                    continue

                # Extract reasoning/chain-of-thought (when available in plaintext)
                reasoning = data.get("reasoningText", "")
                if reasoning and reasoning.strip():
                    current_turn["assistant_messages"].append(
                        f"*[Reasoning]:* {redact(reasoning)}"
                    )

                # Extract prose content (non-tool-call text)
                content = data.get("content", "")
                if content and content.strip():
                    current_turn["assistant_messages"].append(redact(content))

                # Extract tool requests (names + key args)
                for tr in data.get("toolRequests", []):
                    tool_name = tr.get("name", "")
                    if tool_name in SKIP_TOOL_NAMES:
                        continue
                    args = tr.get("arguments", {})
                    tool_call_id = tr.get("toolCallId", "")
                    # Summarize args — redact raw args before truncation in analysis mode
                    raw_args = _redact_value(args) if analysis else args
                    args_summary = _summarize_tool_args(tool_name, raw_args)
                    if analysis:
                        args_summary = _redact_analysis_text(args_summary)
                    tc: dict[str, Any] = {
                        "id": tool_call_id,
                        "tool": tool_name,
                        "args": args_summary,
                        "result": None,  # filled by execution_complete
                        "success": None,
                    }
                    if analysis:
                        tc["duration_ms"] = None
                        if tool_call_id:
                            if tool_call_id not in inflight_tools and len(inflight_tools) >= _MAX_INFLIGHT_TOOL_STARTS:
                                inflight_tools.pop(next(iter(inflight_tools)))
                            inflight_tools[tool_call_id] = {
                                "id": tool_call_id,
                                "tool": tool_name,
                                "args": args_summary,
                                "origin_turn": current_turn_idx,
                            }
                    current_turn["tool_calls"].append(tc)

            elif analysis and evt_type == "tool.execution_start":
                call_id = data.get("toolCallId", "")
                if isinstance(call_id, str) and call_id and timestamp:
                    if call_id not in tool_starts and len(tool_starts) >= _MAX_INFLIGHT_TOOL_STARTS:
                        tool_starts.pop(next(iter(tool_starts)))
                    tool_starts[call_id] = timestamp

            elif evt_type == "tool.execution_complete":
                call_id = data.get("toolCallId", "")
                start_ts = tool_starts.pop(call_id, None) if analysis else None
                if current_turn is None:
                    if analysis:
                        inflight_tools.pop(call_id, None)
                    continue
                success = data.get("success", True)
                result = data.get("result", {})
                result_content = (
                    result.get("content", "") if isinstance(result, dict) else str(result)
                )

                # Find matching tool call in current turn, else reconcile cross-turn completion (analysis).
                matched_tc: dict[str, Any] | None = None
                for tc in current_turn["tool_calls"]:
                    if tc["id"] == call_id:
                        matched_tc = tc
                        break
                redactor = _redact_analysis_text if analysis else redact
                if matched_tc is not None:
                    if analysis:
                        inflight_tools.pop(call_id, None)
                    matched_tc["success"] = success
                    matched_tc["result"] = truncate(redactor(str(result_content)), max_tool_output)
                elif analysis and (late_meta := inflight_tools.pop(call_id, None)) is not None:
                    matched_tc = {
                        "id": call_id,
                        "tool": late_meta["tool"],
                        "args": late_meta["args"],
                        "origin_turn": late_meta["origin_turn"],
                        "success": success,
                        "result": truncate(redactor(str(result_content)), max_tool_output),
                        "duration_ms": None,
                    }
                    current_turn["late_tool_completions"].append(matched_tc)

                if analysis and matched_tc is not None:
                    completion_seq += 1
                    matched_tc["completion_seq"] = completion_seq
                    matched_tc["duration_ms"] = _extract_tool_duration_ms(data, start_ts, timestamp)
                    if success is False:
                        err_text = _extract_tool_error(data, max_tool_output)
                        if err_text is not None:
                            matched_tc["error"] = err_text
                        tool_name = matched_tc["tool"]
                        if last_fail_tool == tool_name:
                            fail_streak += 1
                        else:
                            last_fail_tool = tool_name
                            fail_streak = 1
                        if fail_streak >= 2:
                            matched_tc["retry_streak"] = fail_streak
                    else:
                        if last_fail_tool == matched_tc["tool"] and fail_streak >= 2:
                            matched_tc["recovered_after_failures"] = fail_streak
                        last_fail_tool = None
                        fail_streak = 0

            elif analysis and evt_type in ("session.usage_record", "assistant.usage"):
                rec = _extract_usage_record(evt_type, data)
                if rec is not None:
                    if current_turn is not None:
                        evicted, reconciled = _record_call_observation(
                            turn_usage_calls, turn_usage_by_id, pre_usage_by_id,
                            session_usage_by_id, self.late_usage_delta,
                            self.late_model_deltas, self.late_turn_deltas,
                            rec, current_turn_idx,
                        )
                    else:
                        evicted, reconciled = _record_call_observation(
                            pre_usage_calls, pre_usage_by_id, pre_usage_by_id,
                            session_usage_by_id, self.late_usage_delta,
                            self.late_model_deltas, self.late_turn_deltas,
                            rec, 0,
                        )
                    if evicted:
                        self.usage_dedup_evictions += 1
                    if reconciled:
                        self.late_usage_reconciliations += 1

            elif analysis and evt_type in _SUBAGENT_EVENT_TYPES:
                entry = _extract_subagent_event(evt_type, data, timestamp)
                if current_turn is not None:
                    current_turn["subagents"].append(entry)
                else:
                    self.pre_turn_subagents.append(entry)

            elif analysis and evt_type in _ANALYSIS_MARKER_TYPES:
                marker = _extract_marker_event(evt_type, data, timestamp)
                if current_turn is not None:
                    current_turn["markers"].append(marker)
                else:
                    self.pre_turn_markers.append(marker)

        if analysis and pre_usage_calls:
            self.pre_turn_usage = _build_usage_from_calls(pre_usage_calls)
        if current_turn is not None:
            if analysis:
                current_turn["usage"] = _build_usage_from_calls(turn_usage_calls)
            yield current_turn

    def analysis_meta(self) -> dict[str, Any]:
        """Return pre-turn analysis metadata and timestamp bounds collected during iteration."""
        return {
            "pre_turn_markers": list(self.pre_turn_markers),
            "pre_turn_subagents": list(self.pre_turn_subagents),
            "pre_turn_usage": self.pre_turn_usage,
            "late_usage_delta": dict(self.late_usage_delta),
            "late_model_deltas": {k: dict(v) for k, v in self.late_model_deltas.items()},
            "late_turn_deltas": {k: dict(v) for k, v in self.late_turn_deltas.items()},
            "late_usage_reconciliations": self.late_usage_reconciliations,
            "usage_dedup_evictions": self.usage_dedup_evictions,
            "first_timestamp": self.first_timestamp,
            "last_timestamp": self.last_timestamp,
        }


def parse_events(
    session_dir: Path,
    cutoff: str | None,
    max_tool_output: int,
    since: str | None = None,
    *,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """Parse events.jsonl into structured sections.

    Returns a dict with keys ``session_start`` and ``turns`` (and
    ``analysis_meta`` when ``profile="analysis"``; ``turns`` also carries the
    metadata attributes so existing ``parse_events`` -> ``write_segments`` /
    ``format_digest`` callers preserve pre-turn markers and bounds automatically).
    """
    stream = TurnStream(session_dir, cutoff, max_tool_output, since=since, profile=profile)
    turns = list(stream)
    if profile == "analysis":
        meta = stream.analysis_meta()
        return {
            "session_start": stream.session_start,
            "turns": _AnalysisTurns(turns, meta),
            "analysis_meta": meta,
        }
    return {
        "session_start": stream.session_start,
        "turns": turns,
    }


def _kv_details(item: dict[str, Any], fields: tuple[tuple[str, str], ...]) -> list[str]:
    return [f"{label}={item[key]}" for label, key in fields if item.get(key)]


def _format_marker_line(marker: dict[str, Any]) -> str:
    mtype = marker.get("type", "")
    if mtype == "skill.invoked":
        d = _kv_details(marker, (("plugin", "plugin_name"), ("source", "source"), ("trigger", "trigger")))
        return f"- `[skill.invoked]` `{marker.get('name', '')}`" + (f" ({', '.join(d)})" if d else "")
    if mtype == "instruction.update":
        d = _kv_details(marker, (("authority", "authority"), ("boundary", "boundary"), ("lifetime", "lifetime")))
        d.append(f"chars={marker.get('content_chars', 0)}")
        return f"- `[instruction.update]` `{marker.get('name') or 'unnamed'}` ({', '.join(d)})"
    if mtype == "session.compaction_start":
        d = _kv_details(marker, (("trigger", "trigger"),))
        cur, lim = marker.get("current_tokens"), marker.get("token_limit")
        if cur is not None:
            d.append(f"tokens={cur:,}/{lim:,}" if lim is not None else f"tokens={cur:,}")
        return f"- `[compaction.start]` {' '.join(d)}".rstrip()
    if mtype == "session.compaction_complete":
        d = [f"outcome={marker['outcome']}"] if marker.get("outcome") else ([f"success={marker['success']}"] if marker.get("success") is not None else [])
        pre, post, rem = marker.get("pre_tokens"), marker.get("post_tokens"), marker.get("tokens_removed")
        if pre is not None and post is not None:
            d.append(f"tokens={pre:,}->{post:,}" + (f" (-{rem:,})" if rem is not None else ""))
        for fmt, k in (("messages_removed={}", "messages_removed"), ("duration={}ms", "duration_ms")):
            if marker.get(k) is not None:
                d.append(fmt.format(marker[k]))
        return f"- `[compaction.complete]` {' '.join(d)}".rstrip()
    if mtype == "session.context_cleared":
        d = [f"messages_cleared={marker['messages_cleared']}"] if marker.get("messages_cleared") is not None else []
        if marker.get("has_initial_message"):
            d.append("has_initial_message=true")
        return f"- `[context_cleared]` {' '.join(d)}".rstrip()
    return f"- `[{mtype}]`"


def _format_subagent_line(entry: dict[str, Any]) -> str:
    ev, name = entry.get("event", ""), entry.get("agent_name") or entry.get("agent_display_name") or "subagent"
    d = [f"{lbl}=`{entry[k]}`" for lbl, k in (("id", "tool_call_id"), ("parent", "parent_tool_call_id"), ("model", "model")) if entry.get(k)]
    if ev == "started":
        d.extend(_kv_details(entry, (("type", "agent_type"), ("mode", "execution_mode"))))
    elif ev == "completed":
        if entry.get("cancelled"):
            d.append("cancelled=true")
        d.extend(fmt.format(entry[k]) for fmt, k in (("duration={}ms", "duration_ms"), ("tokens={:,}", "total_tokens"), ("tools={}", "total_tool_calls")) if entry.get(k) is not None)
    elif ev == "failed":
        if entry.get("duration_ms") is not None:
            d.append(f"duration={entry['duration_ms']}ms")
        if entry.get("error"):
            d.append(f"error={entry['error']}")
    return f"- `[subagent.{ev}]` `{name}`" + (f" ({', '.join(d)})" if d else "")


def _summarize_tool_args(tool_name: str, args: dict[str, Any]) -> str:
    """Produce a brief summary of tool call arguments."""
    if not args:
        return ""

    # For shell/powershell commands, show the command
    if tool_name in ("powershell", "bash"):
        cmd = args.get("command", "")
        desc = args.get("description", "")
        if desc:
            return f"{desc}: {truncate(cmd, 200)}"
        return truncate(cmd, 200)

    # For file operations, show the path
    if tool_name in ("view", "create", "edit"):
        path = args.get("path", "")
        if tool_name == "edit":
            old = args.get("old_str", "")
            return f"{path} (edit: {truncate(old, 80)})"
        return str(path)

    # For grep/glob, show the pattern
    if tool_name in ("grep", "glob"):
        pattern = args.get("pattern", "")
        path = args.get("path", "")
        return f"pattern={pattern}" + (f" in {path}" if path else "")

    # For task/sub-agents, show the description
    if tool_name == "task":
        desc = args.get("description", "")
        agent = args.get("agent_type", "")
        return f"{agent}: {desc}"

    # For session_store_sql / sql
    if tool_name in ("session_store_sql", "sql"):
        return str(args.get("description", "") or truncate(args.get("query", ""), 120))

    # For web_fetch / web_search
    if tool_name in ("web_fetch", "web_search"):
        return str(args.get("url", "") or args.get("query", ""))

    # For skill invocation
    if tool_name == "skill":
        return str(args.get("skill", ""))

    # For ask_user
    if tool_name == "ask_user":
        return truncate(args.get("question", ""), 150)

    # For MCP tools, show the tool name hint and compact args
    compact = json.dumps(args, separators=(",", ":"), default=str)
    return truncate(compact, 200)
