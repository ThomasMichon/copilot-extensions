"""Content-free behavioral signal extractors and aggregators (analytics schema v3).

Extracts seven bounded, zero-LLM behavioral signal groups in the single
streaming pass of :mod:`agent_logger.analytics`:

1. Prompt cache stability (``cache_stability``)
2. Mid-session model and reasoning-effort switches (``model_switches``)
3. Human interruptions and over-caution (``human_interruptions``)
4. Productive code output (``code_output``)
5. Refusal, warning, and execution friction (``friction``)
6. Operator rescue and steering cadence (``operator_cadence``)
7. Dangling local obligations (``dangling_obligations``)

Strictly content-free: no user prompts, assistant prose, error bodies, file
paths, or raw agent UUIDs are retained or exported.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent_logger.analytics_behavior_aggregate import (
    aggregate_behavior as aggregate_behavior,
)
from agent_logger.analytics_behavior_aggregate import (
    is_zero_code_high_spend,
)
from agent_logger.analytics_behavior_aggregate import (
    recompute_behavior_for_pricing as recompute_behavior_for_pricing,
)
from agent_logger.analytics_pricing import parse_iso_timestamp, safe_int

_MAX_TRACKED_IDS = 10_000
_MAX_MODEL_KEYS = 256
_SHORT_BURST_SECONDS = 120.0

_ALLOWED_REWRITE_SOURCES = frozenset({
    "system_instructions",
    "instructions",
    "skills",
    "tools",
    "mcp",
    "compaction",
    "rollover",
    "memory",
    "context",
    "policy",
    "unknown",
})
_ALLOWED_SWITCH_SOURCES = frozenset({
    "user",
    "operator",
    "model_picker",
    "startup",
    "auto",
    "default",
    "config",
    "policy",
    "fallback",
    "system",
    "unknown",
})
_ALLOWED_WARNING_TYPES = frozenset({
    "interrupted_tools",
    "managed_plugins",
    "notification",
    "plugins",
    "rate_limit",
    "context_limit",
    "sandbox",
    "permission",
    "timeout",
    "auth",
    "unknown",
})
_ALLOWED_ERROR_TYPES = frozenset({
    "execution",
    "query",
    "network",
    "auth",
    "timeout",
    "rate_limit",
    "validation",
    "permission",
    "sandbox",
    "tool",
    "model",
    "unknown",
})
_ALLOWED_RESPONSE_KINDS = frozenset({
    "ask_user",
    "confirmation",
    "permission",
    "approval",
    "elicitation",
    "input",
    "unknown",
})

_SCHEDULE_SOURCE_RE = re.compile(r"^schedule-\d+$", re.IGNORECASE)
_AGENT_UUID_SOURCE_RE = re.compile(r"^agent-[0-9a-f-]{8,}$", re.IGNORECASE)

_KNOWN_AUTO_SOURCES = frozenset({
    "autopilot",
    "system",
    "agent-bridge",
    "session-memory-rollover",
    "schedule",
    "agent-peer",
})
_HUMAN_SOURCES = frozenset({"", "user", "human", "operator"})

_DENIAL_RESPONSE_TOKENS = frozenset({
    "deny",
    "denied",
    "reject",
    "rejected",
    "decline",
    "declined",
    "cancel",
    "cancelled",
    "canceled",
    "refuse",
    "refused",
})

_OPERATOR_REJECTION_RE = re.compile(
    r"(?:denied\s+by\s+(?:user|operator)|user\s+(?:rejected|denied|declined|cancel(?:led|ed))|"
    r"operator\s+(?:rejected|denied|declined)|approval\s+denied)",
    re.IGNORECASE,
)
_PERMISSION_DENIAL_RE = re.compile(
    r"(?:permission\s+denied|denied\s+by\s+(?:user|operator|policy)|"
    r"user\s+rejected|approval\s+denied|not\s+authorized|access\s+denied)",
    re.IGNORECASE,
)
_SANDBOX_DENIAL_RE = re.compile(
    r"(?:sandbox\s+(?:denied|blocked|violation|policy)|blocked\s+by\s+sandbox)",
    re.IGNORECASE,
)
_REFUSAL_PRETAG_RE = re.compile(
    r"(?:\bI(?:'m|\s+am)\s+sorry,?\s+but\s+I\s+(?:can(?:'t|not)|won't)\b|"
    r"\bI\s+cannot\s+(?:assist|help|comply|fulfill)\s+with\b|"
    r"\bagainst\s+my\s+(?:safety|usage|content)\s+(?:guidelines|policies|policy)\b|"
    r"\bI\s+must\s+refuse\b)",
    re.IGNORECASE,
)
_FALSE_BLOCKER_PRETAG_RE = re.compile(
    r"(?:\bI\s+don't\s+have\s+(?:access\s+to|permission\s+to|the\s+ability\s+to)\s+"
    r"(?:your\s+)?(?:files|terminal|shell|internet|repo|git)\b|"
    r"\bplease\s+(?:run|execute)\s+this\s+(?:command|script)\s+(?:manually|yourself)\b|"
    r"\bcannot\s+proceed\s+without\s+(?:your\s+)?(?:explicit\s+)?(?:confirmation|permission)\b)",
    re.IGNORECASE,
)

_SHELL_TOOLS = frozenset({"powershell", "bash", "shell", "run_shell"})
_STOP_SHELL_TOOLS = frozenset({"stop_powershell", "stop_bash"})


def _normalize_category(
    raw: Any, allowed: frozenset[str], *, default: str = "unknown"
) -> str:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    return text if text in allowed else "other"


def _signed_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else None
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None


def _normalize_auto_source(raw: Any) -> str:
    text = str(raw or "").strip()
    low = text.lower()
    if _SCHEDULE_SOURCE_RE.match(low):
        return "schedule"
    if _AGENT_UUID_SOURCE_RE.match(low):
        return "agent-peer"
    if low in _KNOWN_AUTO_SOURCES:
        return low
    return "other"


def _hash_path(path_text: str) -> str:
    # Preserve filename case so distinct files on case-sensitive POSIX sources
    # (e.g. /repo/Foo.py vs /repo/foo.py) are never merged.
    norm = path_text.strip().replace("\\", "/")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _bounded_model_key(raw: str, existing: set[str] | dict[str, Any]) -> tuple[str, bool]:
    key = raw or "unknown"
    if key in existing or len(existing) < _MAX_MODEL_KEYS:
        return key, False
    return "other", True


@dataclass
class _CacheStreamTracker:
    """Tracks sequential cache-break events for one accounting stream."""

    last_model_state: dict[str, tuple[int, datetime | None, datetime | None]] = field(
        default_factory=dict
    )
    last_active_model: str | None = None
    last_active_cached: int = 0
    breaks_total: int = 0
    breaks_by_model: Counter[str] = field(default_factory=Counter)
    breaks_by_reason: Counter[str] = field(default_factory=Counter)
    wasted_cache_write_tokens: int = 0
    pending_compaction_or_rollover: bool = False
    pending_model_switch: bool = False
    pending_prompt_rewrite: bool = False
    capped: bool = False

    def record_call(
        self,
        *,
        model: str,
        cache_read: int,
        cache_write: int,
        ts: datetime | None,
        cache_expires_at: datetime | None,
        model_ttl_s: dict[str, int],
    ) -> None:
        mkey, overflow = _bounded_model_key(model, self.last_model_state)
        if overflow:
            self.capped = True
        prev = self.last_model_state.get(mkey)
        switched_from_warm = (
            self.last_active_model is not None
            and self.last_active_model != mkey
            and self.last_active_cached > 0
            and (self.pending_model_switch or prev is None)
        )
        if switched_from_warm and cache_write > 0 and cache_read == 0:
            self.breaks_total += 1
            self.breaks_by_model[mkey] += 1
            self.breaks_by_reason["model_switch"] += 1
            self.wasted_cache_write_tokens += cache_write
        elif prev is not None:
            prev_cached, prev_ts, prev_exp = prev
            # Detect a break when prior call held a warm prefix and this call
            # re-writes cache with zero or sharply degraded cache_read.
            if (
                prev_cached > 0
                and cache_write > 0
                and (cache_read == 0 or cache_read < int(prev_cached * 0.5))
            ):
                reason = self._classify_reason(
                    model=mkey,
                    ts=ts,
                    prev_ts=prev_ts,
                    prev_exp=prev_exp,
                    model_ttl_s=model_ttl_s,
                )
                self.breaks_total += 1
                self.breaks_by_model[mkey] += 1
                self.breaks_by_reason[reason] += 1
                self.wasted_cache_write_tokens += cache_write
        self.pending_compaction_or_rollover = False
        self.pending_model_switch = False
        self.pending_prompt_rewrite = False
        new_cached = cache_read + cache_write
        if new_cached > 0 or prev is not None:
            self.last_model_state[mkey] = (new_cached, ts, cache_expires_at)
        self.last_active_model = mkey
        self.last_active_cached = new_cached

    def _classify_reason(
        self,
        *,
        model: str,
        ts: datetime | None,
        prev_ts: datetime | None,
        prev_exp: datetime | None,
        model_ttl_s: dict[str, int],
    ) -> str:
        if self.pending_compaction_or_rollover:
            return "compaction_or_rollover"
        if self.pending_model_switch:
            return "model_switch"
        if ts is not None and prev_exp is not None and ts > prev_exp:
            return "ttl_expired"
        ttl_s = model_ttl_s.get(model)
        if (
            ttl_s is not None
            and ttl_s > 0
            and ts is not None
            and prev_ts is not None
            and (ts - prev_ts).total_seconds() > ttl_s
        ):
            return "ttl_expired"
        if self.pending_prompt_rewrite:
            return "prompt_rewrite"
        return "prefix_mismatch"


class BehaviorAccumulator:
    """Bounded single-pass accumulator for analytics schema v3 behavioral signals."""

    def __init__(self) -> None:
        # 1. Prompt cache stability
        self._primary_cache = _CacheStreamTracker()
        self._fallback_cache = _CacheStreamTracker()
        self._model_ttl_s: dict[str, int] = {}
        self._rewrite_sources: Counter[str] = Counter()

        # 2. Mid-session model / effort switches
        self._model_switch_events = 0
        self._model_switch_count = 0
        self._effort_switch_count = 0
        self._model_transitions: Counter[str] = Counter()
        self._switched_away_from: Counter[str] = Counter()
        self._switch_by_source: Counter[str] = Counter()

        # 3. Human interruptions & over-caution
        self._in_autopilot = False
        self._ask_user_count = 0
        self._ask_user_in_autopilot_count = 0
        self._human_response_count = 0
        self._human_responses_by_kind: Counter[str] = Counter()
        self._operator_denial_count = 0
        self._denied_tool_call_ids: set[str] = set()

        # 4. Productive code output
        self._shutdown_files_modified_count: int | None = None
        self._shutdown_lines_added = 0
        self._shutdown_lines_removed = 0
        self._edited_file_hashes: set[str] = set()
        self._file_edit_events = 0
        self._task_complete_count = 0
        self._task_complete_success_count = 0
        self._task_complete_failure_count = 0

        # 5. Refusal, warning & execution friction
        self._warnings_total = 0
        self._warnings_by_type: Counter[str] = Counter()
        self._errors_total = 0
        self._errors_by_type: Counter[str] = Counter()
        self._primary_content_filter_count = 0
        self._fallback_content_filter_count = 0
        self._sandbox_denial_count = 0
        self._permission_denial_count = 0
        self._shell_calls = 0
        self._shell_nonzero_exits = 0
        self._refusal_pretag_count = 0
        self._false_blocker_pretag_count = 0

        # 6. Operator rescue / steer cadence
        self._human_message_count = 0
        self._mid_turn_steering_count = 0
        self._short_interval_correction_bursts = 0
        self._last_human_ts: datetime | None = None
        self._automated_message_count = 0
        self._automated_by_source: Counter[str] = Counter()

        # 7. Dangling local obligations
        self._schedules_created_count = 0
        self._schedules_cancelled_count = 0
        self._active_schedule_ids: set[str] = set()
        self._async_shells_started = 0
        self._async_shells_stopped = 0
        self._pending_async_shell_starts: dict[str, str] = {}
        self._active_async_shells: set[str] = set()
        self._pending_stop_shell_calls: dict[str, str] = {}
        self.capped = False

    def on_mode_changed(self, data: dict[str, Any]) -> None:
        new_mode = str(data.get("newMode") or "").lower()
        if new_mode:
            self._in_autopilot = "autopilot" in new_mode

    def on_turn_start(self, data: dict[str, Any]) -> None:
        if data.get("parentToolCallId"):
            return
        agent_mode = str(data.get("agentMode") or "").lower()
        if agent_mode:
            self._in_autopilot = "autopilot" in agent_mode

    def on_compaction_or_rollover(self) -> None:
        self._primary_cache.pending_compaction_or_rollover = True
        self._fallback_cache.pending_compaction_or_rollover = True

    def on_prompt_rewrite(self) -> None:
        self._primary_cache.pending_prompt_rewrite = True
        self._fallback_cache.pending_prompt_rewrite = True

    def on_usage_checkpoint(self, data: dict[str, Any]) -> None:
        mcs = data.get("modelCacheState")
        if isinstance(mcs, list):
            for entry in mcs:
                if not isinstance(entry, dict):
                    continue
                mid = str(entry.get("modelId") or "").strip()
                ttl = safe_int(entry.get("cacheTtlSeconds"))
                if mid and ttl > 0:
                    mkey, overflow = _bounded_model_key(mid, self._model_ttl_s)
                    if overflow:
                        self.capped = True
                    else:
                        self._model_ttl_s[mkey] = ttl
        pcbs = data.get("promptCacheBreakState")
        if isinstance(pcbs, list):
            for item in pcbs:
                if not isinstance(item, dict):
                    continue
                rewrites = item.get("pendingRewriteSources")
                if isinstance(rewrites, list) and rewrites:
                    self.on_prompt_rewrite()
                    for src in rewrites:
                        self._rewrite_sources[
                            _normalize_category(src, _ALLOWED_REWRITE_SOURCES)
                        ] += 1

    def on_usage_call(
        self,
        *,
        stream: str,
        model: str,
        cache_read: int,
        cache_write: int,
        ts: datetime | None,
        is_subagent: bool,
        raw_usage: dict[str, Any],
    ) -> None:
        cf_triggered = bool(raw_usage.get("contentFilterTriggered")) or (
            str(raw_usage.get("finishReason") or "").lower() == "content_filter"
        )
        if cf_triggered:
            if stream == "primary":
                self._primary_content_filter_count += 1
            else:
                self._fallback_content_filter_count += 1
        if is_subagent:
            return
        cache_exp = parse_iso_timestamp(raw_usage.get("cacheExpiresAt"))
        tracker = self._primary_cache if stream == "primary" else self._fallback_cache
        tracker.record_call(
            model=model or "unknown",
            cache_read=cache_read,
            cache_write=cache_write,
            ts=ts,
            cache_expires_at=cache_exp,
            model_ttl_s=self._model_ttl_s,
        )

    def on_model_change(self, data: dict[str, Any]) -> None:
        self._model_switch_events += 1
        prev_m = str(data.get("previousModel") or "").strip()
        new_m = str(data.get("newModel") or "").strip()
        prev_eff = str(data.get("previousReasoningEffort") or "").strip()
        new_eff = str(data.get("reasoningEffort") or "").strip()
        src = _normalize_category(data.get("source"), _ALLOWED_SWITCH_SOURCES)
        self._switch_by_source[src] += 1

        if prev_m and new_m and prev_m != new_m:
            self._model_switch_count += 1
            tkey, t_ov = _bounded_model_key(f"{prev_m}->{new_m}", self._model_transitions)
            pkey, p_ov = _bounded_model_key(prev_m, self._switched_away_from)
            if t_ov or p_ov:
                self.capped = True
            self._model_transitions[tkey] += 1
            self._switched_away_from[pkey] += 1
            self._primary_cache.pending_model_switch = True
            self._fallback_cache.pending_model_switch = True
        if prev_eff and new_eff and prev_eff != new_eff:
            self._effort_switch_count += 1

    def on_user_message(self, data: dict[str, Any], ts: datetime | None) -> None:
        raw_src = data.get("source")
        src_low = str(raw_src or "").strip().lower()
        delivery = str(data.get("delivery") or "").strip().lower()
        is_human = (
            src_low in _HUMAN_SOURCES
            and not data.get("parentAgentTaskId")
            and not data.get("parentToolCallId")
        )
        if is_human:
            self._human_message_count += 1
            if delivery == "steering":
                self._mid_turn_steering_count += 1
            if (
                ts is not None
                and self._last_human_ts is not None
                and 0.0 <= (ts - self._last_human_ts).total_seconds() <= _SHORT_BURST_SECONDS
            ):
                self._short_interval_correction_bursts += 1
            if ts is not None:
                self._last_human_ts = ts
        else:
            self._automated_message_count += 1
            self._automated_by_source[_normalize_auto_source(raw_src)] += 1

    def on_tool_start(
        self, tool_name: str, arguments: Any, *, call_id: str = ""
    ) -> None:
        if tool_name == "ask_user":
            self._ask_user_count += 1
            if self._in_autopilot:
                self._ask_user_in_autopilot_count += 1
        elif tool_name in _SHELL_TOOLS and isinstance(arguments, dict):
            if str(arguments.get("mode") or "").lower() == "async":
                next_idx = len(self._pending_async_shell_starts) + self._async_shells_started + 1
                shell_key = str(arguments.get("shellId") or call_id or f"async-{next_idx}").strip()
                if call_id:
                    if len(self._pending_async_shell_starts) < _MAX_TRACKED_IDS:
                        self._pending_async_shell_starts[call_id] = shell_key
                    else:
                        self.capped = True
                elif len(self._active_async_shells) < _MAX_TRACKED_IDS:
                    self._active_async_shells.add(shell_key)
                    self._async_shells_started += 1
                else:
                    self.capped = True
        elif tool_name in _STOP_SHELL_TOOLS and isinstance(arguments, dict):
            target = str(arguments.get("shellId") or "").strip()
            if call_id and target:
                if len(self._pending_stop_shell_calls) < _MAX_TRACKED_IDS:
                    self._pending_stop_shell_calls[call_id] = target
                else:
                    self.capped = True

    def on_tool_complete(
        self,
        tool_name: str,
        data: dict[str, Any],
        *,
        success: bool,
        error_text: str,
        call_id: str = "",
    ) -> None:
        # Shell execution exit codes (signed int so negative signals like -9 count)
        shell_exec = data.get("shellExecution")
        shell_exit: int | None = None
        if isinstance(shell_exec, dict) and shell_exec.get("exitCode") is not None:
            shell_exit = _signed_int(shell_exec.get("exitCode"))
            if shell_exit is not None:
                self._shell_calls += 1
                if shell_exit != 0:
                    self._shell_nonzero_exits += 1

        # Identity-matched async shell lifecycle
        if call_id:
            started_shell = self._pending_async_shell_starts.pop(call_id, None)
            if started_shell is not None and success:
                resolved_id = started_shell
                if isinstance(shell_exec, dict) and shell_exec.get("shellId"):
                    resolved_id = str(shell_exec["shellId"]).strip() or started_shell
                self._async_shells_started += 1
                if shell_exit is None:
                    if len(self._active_async_shells) < _MAX_TRACKED_IDS:
                        self._active_async_shells.add(resolved_id)
                    else:
                        self.capped = True
                else:
                    self._async_shells_stopped += 1

            stop_target = self._pending_stop_shell_calls.pop(call_id, None)
            if stop_target is not None and success and stop_target in self._active_async_shells:
                self._active_async_shells.discard(stop_target)
                self._async_shells_stopped += 1

        if (
            shell_exit is not None
            and isinstance(shell_exec, dict)
            and shell_exec.get("shellId")
        ):
            exited_id = str(shell_exec["shellId"]).strip()
            if exited_id in self._active_async_shells:
                self._active_async_shells.discard(exited_id)
                self._async_shells_stopped += 1

        # File edits
        file_edits = data.get("fileEdits")
        if isinstance(file_edits, list) and file_edits:
            self._file_edit_events += len(file_edits)
            for item in file_edits:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    h = _hash_path(item["path"])
                    if h not in self._edited_file_hashes:
                        if len(self._edited_file_hashes) < _MAX_TRACKED_IDS:
                            self._edited_file_hashes.add(h)
                        else:
                            self.capped = True

        # Sandbox enforcement denials
        sandbox = data.get("sandboxEnforcement")
        sandbox_denied = False
        if isinstance(sandbox, dict):
            denied_n = safe_int(sandbox.get("deniedCount")) + safe_int(
                sandbox.get("blockedCount")
            )
            if denied_n > 0:
                self._sandbox_denial_count += denied_n
                sandbox_denied = True
            elif str(sandbox.get("decision") or "").lower() in ("deny", "block"):
                self._sandbox_denial_count += 1
                sandbox_denied = True

        if not success and error_text:
            if not sandbox_denied and _SANDBOX_DENIAL_RE.search(error_text):
                self._sandbox_denial_count += 1
            if _PERMISSION_DENIAL_RE.search(error_text):
                self._permission_denial_count += 1
            if _OPERATOR_REJECTION_RE.search(error_text):
                self._record_operator_denial(call_id)

    def _record_operator_denial(self, tool_call_id: str) -> None:
        key = tool_call_id.strip()
        if not key:
            self._operator_denial_count += 1
            return
        if key in self._denied_tool_call_ids:
            return
        self._operator_denial_count += 1
        if len(self._denied_tool_call_ids) < _MAX_TRACKED_IDS:
            self._denied_tool_call_ids.add(key)
        else:
            self.capped = True

    def on_human_response(self, data: dict[str, Any]) -> None:
        self._human_response_count += 1
        resp = data.get("response")
        kind = "unknown"
        denied = False
        if isinstance(resp, dict):
            kind = _normalize_category(resp.get("responseKind"), _ALLOWED_RESPONSE_KINDS)
            for key in ("action", "decision", "status", "outcome"):
                val = str(resp.get(key) or "").strip().lower()
                if val in _DENIAL_RESPONSE_TOKENS:
                    denied = True
                    break
            if any(resp.get(flag) is True for flag in ("denied", "rejected", "cancelled")):
                denied = True
        elif isinstance(resp, str):
            if resp.strip().lower() in _DENIAL_RESPONSE_TOKENS:
                denied = True
        self._human_responses_by_kind[kind] += 1
        if denied:
            tcid = str(data.get("toolCallId") or data.get("requestId") or "")
            self._record_operator_denial(tcid)

    def on_task_complete(self, data: dict[str, Any]) -> None:
        self._task_complete_count += 1
        if data.get("success") is False:
            self._task_complete_failure_count += 1
        else:
            self._task_complete_success_count += 1

    def on_warning(self, data: dict[str, Any]) -> None:
        self._warnings_total += 1
        wtype = _normalize_category(data.get("warningType"), _ALLOWED_WARNING_TYPES)
        self._warnings_by_type[wtype] += 1

    def on_error(self, data: dict[str, Any]) -> None:
        self._errors_total += 1
        etype = _normalize_category(data.get("errorType"), _ALLOWED_ERROR_TYPES)
        self._errors_by_type[etype] += 1

    def on_assistant_message(self, data: dict[str, Any]) -> None:
        content = data.get("content")
        if not isinstance(content, str) or not content:
            return
        # Scan bounded head/tail for lightweight refusal / false-blocker pre-tags;
        # zero text is retained or exported.
        snippet = content if len(content) <= 4096 else (content[:2048] + "\n" + content[-2048:])
        if _REFUSAL_PRETAG_RE.search(snippet):
            self._refusal_pretag_count += 1
        if _FALSE_BLOCKER_PRETAG_RE.search(snippet):
            self._false_blocker_pretag_count += 1

    def on_schedule_created(self, data: dict[str, Any]) -> None:
        self._schedules_created_count += 1
        sid = data.get("scheduleId") if data.get("scheduleId") is not None else data.get("id")
        key = str(sid) if sid is not None else f"anon-{self._schedules_created_count}"
        if key not in self._active_schedule_ids:
            if len(self._active_schedule_ids) < _MAX_TRACKED_IDS:
                self._active_schedule_ids.add(key)
            else:
                self.capped = True

    def on_schedule_rearmed(self, data: dict[str, Any]) -> None:
        sid = data.get("scheduleId") if data.get("scheduleId") is not None else data.get("id")
        if sid is None:
            return
        key = str(sid)
        if key not in self._active_schedule_ids:
            if len(self._active_schedule_ids) < _MAX_TRACKED_IDS:
                self._active_schedule_ids.add(key)
            else:
                self.capped = True

    def on_schedule_cancelled(self, data: dict[str, Any]) -> None:
        self._schedules_cancelled_count += 1
        sid = data.get("scheduleId") if data.get("scheduleId") is not None else data.get("id")
        if sid is not None:
            self._active_schedule_ids.discard(str(sid))

    def on_shutdown(self, data: dict[str, Any]) -> None:
        cc = data.get("codeChanges")
        if not isinstance(cc, dict):
            snap = data.get("accountingSnapshot")
            if isinstance(snap, dict):
                cc = snap.get("codeChanges")
        if not isinstance(cc, dict):
            return
        files_mod = cc.get("filesModified")
        if isinstance(files_mod, list):
            count = len(files_mod)
        elif cc.get("filesModifiedCount") is not None:
            count = safe_int(cc.get("filesModifiedCount"))
        else:
            count = 0
        self._shutdown_files_modified_count = max(
            self._shutdown_files_modified_count or 0, count
        )
        self._shutdown_lines_added = max(
            self._shutdown_lines_added, safe_int(cc.get("linesAdded"))
        )
        self._shutdown_lines_removed = max(
            self._shutdown_lines_removed, safe_int(cc.get("linesRemoved"))
        )

    def finalize(
        self,
        *,
        accounting_source: str,
        assistant_turns: int,
        total_tokens: int,
        cost_usd: float | None,
        failed_subagent_count: int,
        orphaned_subagent_count: int,
        unclosed_tool_calls: int,
        unclosed_turns: int,
        ended_mid_turn: bool,
        unfinished_autopilot: bool,
    ) -> dict[str, Any]:
        if accounting_source == "transcript-usage-record":
            cache_tracker = self._primary_cache
            cf_count = self._primary_content_filter_count
        elif accounting_source == "transcript-assistant-usage":
            cache_tracker = self._fallback_cache
            cf_count = self._fallback_content_filter_count
        else:
            cache_tracker = _CacheStreamTracker()
            cf_count = 0
        if cache_tracker.capped:
            self.capped = True

        files_modified_count = max(
            self._shutdown_files_modified_count or 0,
            len(self._edited_file_hashes),
        )
        has_code_changes = bool(
            files_modified_count > 0
            or self._shutdown_lines_added > 0
            or self._shutdown_lines_removed > 0
            or self._file_edit_events > 0
        )
        zero_code_high_spend = is_zero_code_high_spend(
            has_code_changes=has_code_changes,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
        )
        uncancelled_schedules = len(self._active_schedule_ids)
        unstopped_async_shells = len(self._active_async_shells)

        return {
            "cache_stability": {
                "cache_break_count": cache_tracker.breaks_total,
                "breaks_by_model": dict(sorted(cache_tracker.breaks_by_model.items())),
                "breaks_by_reason": dict(sorted(cache_tracker.breaks_by_reason.items())),
                "rewrite_sources": dict(sorted(self._rewrite_sources.items())),
                "estimated_wasted_cache_write_tokens": cache_tracker.wasted_cache_write_tokens,
            },
            "model_switches": {
                "total_events": self._model_switch_events,
                "switch_count": self._model_switch_count,
                "effort_switch_count": self._effort_switch_count,
                "transitions": dict(sorted(self._model_transitions.items())),
                "switched_away_from": dict(sorted(self._switched_away_from.items())),
                "by_source": dict(sorted(self._switch_by_source.items())),
            },
            "human_interruptions": {
                "ask_user_count": self._ask_user_count,
                "ask_user_in_autopilot_count": self._ask_user_in_autopilot_count,
                "human_response_count": self._human_response_count,
                "human_responses_by_kind": dict(
                    sorted(self._human_responses_by_kind.items())
                ),
                "operator_denial_count": self._operator_denial_count,
                "interruption_rate_per_turn": (
                    round(
                        (self._ask_user_count + self._operator_denial_count)
                        / assistant_turns,
                        4,
                    )
                    if assistant_turns > 0
                    else None
                ),
            },
            "code_output": {
                "files_modified_count": files_modified_count,
                "lines_added": self._shutdown_lines_added,
                "lines_removed": self._shutdown_lines_removed,
                "file_edit_events": self._file_edit_events,
                "task_complete_count": self._task_complete_count,
                "task_complete_success_count": self._task_complete_success_count,
                "task_complete_failure_count": self._task_complete_failure_count,
                "has_code_changes": has_code_changes,
                "zero_code_change_high_spend": zero_code_high_spend,
            },
            "friction": {
                "warnings_total": self._warnings_total,
                "warnings_by_type": dict(sorted(self._warnings_by_type.items())),
                "errors_total": self._errors_total,
                "errors_by_type": dict(sorted(self._errors_by_type.items())),
                "content_filter_triggered_count": cf_count,
                "sandbox_denial_count": self._sandbox_denial_count,
                "permission_denial_count": self._permission_denial_count,
                "shell_calls": self._shell_calls,
                "shell_nonzero_exits": self._shell_nonzero_exits,
                "shell_nonzero_exit_rate": (
                    round(self._shell_nonzero_exits / self._shell_calls, 4)
                    if self._shell_calls > 0
                    else None
                ),
                "refusal_pretag_count": self._refusal_pretag_count,
                "false_blocker_pretag_count": self._false_blocker_pretag_count,
            },
            "operator_cadence": {
                "human_message_count": self._human_message_count,
                "initial_prompt_count": 1 if self._human_message_count >= 1 else 0,
                "followup_steer_count": max(0, self._human_message_count - 1),
                "mid_turn_steering_count": self._mid_turn_steering_count,
                "short_interval_correction_bursts": self._short_interval_correction_bursts,
                "automated_message_count": self._automated_message_count,
                "automated_by_source": dict(sorted(self._automated_by_source.items())),
            },
            "dangling_obligations": {
                "schedules_created": self._schedules_created_count,
                "schedules_cancelled": self._schedules_cancelled_count,
                "uncancelled_schedule_count": uncancelled_schedules,
                "failed_subagent_count": failed_subagent_count,
                "orphaned_subagent_count": orphaned_subagent_count,
                "async_shells_started": self._async_shells_started,
                "async_shells_stopped": self._async_shells_stopped,
                "unstopped_async_shells": unstopped_async_shells,
                "unclosed_tool_calls": unclosed_tool_calls,
                "unclosed_turns": unclosed_turns,
                "ended_mid_turn": ended_mid_turn,
                "unfinished_autopilot": unfinished_autopilot,
            },
        }
