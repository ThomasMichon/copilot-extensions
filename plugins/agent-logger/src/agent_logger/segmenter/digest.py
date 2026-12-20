"""Session digest engine -- turn a session's ``events.jsonl`` into Markdown.

Shared by ``collate-session``, ``ramp-up-session``, and analysis charters.
Public surface: :func:`build_session_digest`, :func:`render_session_digest`,
readers (:func:`read_workspace`, :func:`read_checkpoints`, :func:`read_rewind_index`),
section renderers (:func:`format_metadata`, :func:`format_checkpoints`,
:func:`format_turn_stats`, :func:`format_turn`), and :class:`AnalysisCollector`.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from agent_logger.secret_patterns import redact
from agent_logger.segmenter.turn_stream import (
    DEFAULT_PROFILE, TurnStream, _USAGE_SUM_FIELDS, _duration_ms,
    _empty_usage_bucket, _merge_usage_bucket, truncate, validate_profile,
)

DEFAULT_MAX_TOOL_OUTPUT = 600      # chars per tool result body
DEFAULT_MAX_TOTAL = 120_000        # overall output budget (~30k tokens)
DEFAULT_SEGMENT_SIZE = 80_000      # ~20k tokens per segment file
DEFAULT_MAX_ANALYTICS_ITEMS = 1_000
DEFAULT_MAX_STREAK_IDS = 32
DEFAULT_MAX_IDENTITY_CACHE = 4_096

DIGEST_CONTEXT_FILE = "00-context.md"
DIGEST_ANALYTICS_FILE = "00-analytics.json"
ANALYTICS_SCHEMA = "agent-logger.analysis-digest"
ANALYTICS_SCHEMA_VERSION = 1


def fmt_ts(iso: str | None) -> str:
    """Format an ISO timestamp to a readable form."""
    if not iso:
        return "unknown"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return iso


def read_workspace(session_dir: Path) -> dict[str, str]:
    """Parse workspace.yaml (simple key: value format)."""
    ws_file = session_dir / "workspace.yaml"
    if not ws_file.exists():
        return {}
    result: dict[str, str] = {}
    for line in ws_file.read_text(encoding="utf-8").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            result[k.strip()] = v.strip()
    return result


def read_checkpoints(session_dir: Path) -> list[dict[str, str]]:
    """Read checkpoint markdown files, returning list of {filename, content}."""
    cp_dir = session_dir / "checkpoints"
    if not cp_dir.is_dir():
        return []
    results = []
    for f in sorted(cp_dir.iterdir()):
        if f.name == "index.md" or f.suffix != ".md":
            continue
        with contextlib.suppress(Exception):
            results.append({"filename": f.name, "content": f.read_text(encoding="utf-8")})
    return results


def read_rewind_index(session_dir: Path) -> list[dict[str, Any]]:
    """Read rewind-snapshots/index.json for per-turn metadata."""
    idx_file = session_dir / "rewind-snapshots" / "index.json"
    if not idx_file.exists():
        return []
    with contextlib.suppress(Exception):
        data = json.loads(idx_file.read_text(encoding="utf-8"))
        snapshots: list[dict[str, Any]] = data.get("snapshots", [])
        return snapshots
    return []


def format_metadata(
    workspace: dict[str, str], session_start: dict[str, Any],
    cutoff_time: str | None, since_time: str | None = None, *,
    profile: str = DEFAULT_PROFILE,
) -> list[str]:
    """Render the metadata block as lines."""
    validate_profile(profile)
    sid = session_start.get("session_id") or workspace.get("id", "unknown")
    parts = ["# Session Digest\n", "## Metadata\n", f"- **Session ID:** `{sid}`"]
    if profile != DEFAULT_PROFILE:
        parts.append(f"- **Profile:** {profile}")
    parts.append(f"- **Session start:** {fmt_ts(session_start.get('start_time') or workspace.get('created_at'))}")
    if since_time:
        parts.append(f"- **Digest since:** {fmt_ts(since_time)}")
    if cutoff_time:
        parts.append(f"- **Digest cutoff:** {fmt_ts(cutoff_time)}")
    parts.extend((
        f"- **Branch:** {session_start.get('branch') or workspace.get('branch', 'unknown')}",
        f"- **Working dir:** {session_start.get('cwd') or workspace.get('cwd', 'unknown')}",
    ))
    if head := session_start.get("head_commit", ""):
        parts.append(f"- **Head commit:** `{head[:12]}`")
    if summary := workspace.get("summary", ""):
        parts.append(f"- **Auto-summary:** {summary}")
    if cli_ver := session_start.get("version", ""):
        parts.append(f"- **CLI version:** {cli_ver}")
    parts.append("")
    return parts


def format_checkpoints(checkpoints: list[dict[str, str]]) -> list[str]:
    """Render checkpoints as lines."""
    if not checkpoints:
        return []
    parts = [
        "## Checkpoints (pre-compaction summaries)\n",
        "These are curated summaries written by the CLI before context",
        "compaction. They capture work done up to that point.\n",
    ]
    for i, cp in enumerate(checkpoints, 1):
        parts.extend((f"### Checkpoint {i}: {cp['filename']}\n", cp["content"], ""))
    return parts


@dataclass
class TurnStats:
    """Running turn and tool-call counts for the stats section."""

    turns: int = 0
    tool_calls: int = 0
    failed_tool_calls: int = 0

    def add(self, turn: dict[str, Any]) -> None:
        tool_calls = turn.get("tool_calls", [])
        self.turns += 1
        self.tool_calls += len(tool_calls)
        self.failed_tool_calls += sum(1 for tc in tool_calls if tc.get("success") is False)

    @classmethod
    def of(cls, turns: Iterable[dict[str, Any]]) -> TurnStats:
        stats = cls()
        for turn in turns:
            stats.add(turn)
        return stats


_TOKEN_LABELS = (
    ("in", "input_tokens"), ("out", "output_tokens"),
    ("cache_read", "cache_read_tokens"), ("cache_write", "cache_write_tokens"),
    ("reasoning", "reasoning_tokens"),
)


def _fmt_measured(val: int, measured: int, total: int, suffix: str = "") -> str:
    base = f"{val:,}{suffix}"
    return f"{base} (partial {measured}/{total})" if 0 < measured < total else base


class AnalysisCollector:
    """Bounded streaming accumulator for the ``00-analytics.json`` sidecar."""

    def __init__(
        self, *, max_items: int = DEFAULT_MAX_ANALYTICS_ITEMS,
        max_identity_cache: int = DEFAULT_MAX_IDENTITY_CACHE,
    ) -> None:
        self._max_items = max(0, max_items)
        self._max_ids = max(1, max_identity_cache)
        self._totals = _empty_usage_bucket()
        self._models_order: list[str] = []
        self._by_model: dict[str, dict[str, Any]] = {}
        self._segments: list[dict[str, Any]] = []
        self._turns: list[dict[str, Any]] = []
        self._tools: dict[str, dict[str, Any]] = {}
        self._failed_tools: list[dict[str, Any]] = []
        self._retry_streaks: list[dict[str, Any]] = []
        self._active_streak: dict[str, Any] | None = None
        self._subagents: dict[str, dict[str, Any]] = {}
        self._seen_subagent_ids: dict[str, None] = {}
        self._skills: list[dict[str, Any]] = []
        self._instruction_updates: list[dict[str, Any]] = []
        self._compactions: list[dict[str, Any]] = []
        self._context_clears: list[dict[str, Any]] = []
        self._omitted: dict[str, int] = {}
        self._incomplete: dict[str, int] = {}
        self._subagent_seq = self._turn_total = self._total_tool_calls = self._failed_tool_calls = 0
        self._measured_tool_calls = self._streak_count = self._max_streak = self._subagent_total = 0
        self._skill_total = self._instruction_total = self._clear_total = 0
        self._compaction_done_ids: dict[str, None] = {}
        self._compaction_pending_ids: dict[str, None] = {}
        self._compaction_done_total = self._compaction_pending_total = 0
        self._compaction_anon_done = self._compaction_anon_pending = 0
        self._tool_duration_ms: int | None = None
        self._first_turn_ts = self._last_turn_ts = ""

    def _add_bounded_id(self, cache: dict[str, None], key: str, eviction_key: str) -> None:
        if key in cache:
            return
        if len(cache) >= self._max_ids:
            cache.pop(next(iter(cache)))
            self._incomplete[eviction_key] = self._incomplete.get(eviction_key, 0) + 1
        cache[key] = None

    def _append_bounded(self, section: str, target: list[dict[str, Any]], item: dict[str, Any]) -> None:
        if len(target) < self._max_items:
            target.append(item)
        else:
            self._omitted[section] = self._omitted.get(section, 0) + 1

    def _record_usage(self, usage: dict[str, Any] | None) -> None:
        if not usage or not usage.get("api_calls"):
            return
        _merge_usage_bucket(self._totals, usage)
        for model in usage.get("models", []):
            if model not in self._models_order:
                self._models_order.append(model)
        for model, bucket in (usage.get("by_model") or {}).items():
            if model not in self._models_order:
                self._models_order.append(model)
            _merge_usage_bucket(self._by_model.setdefault(model, _empty_usage_bucket()), bucket)

    def _apply_late_usage(
        self, late_total: dict[str, Any] | None, late_by_model: dict[str, dict[str, Any]] | None,
        dedup_evictions: int = 0,
    ) -> None:
        if late_total:
            _merge_usage_bucket(self._totals, late_total)
        for model, bucket in (late_by_model or {}).items():
            if model not in self._models_order:
                self._models_order.append(model)
            _merge_usage_bucket(self._by_model.setdefault(model, _empty_usage_bucket()), bucket)
        if dedup_evictions:
            self._incomplete["usage_dedup_evictions"] = self._incomplete.get("usage_dedup_evictions", 0) + dedup_evictions

    def _record_subagent(self, entry: dict[str, Any], turn_index: int) -> None:
        raw_id = entry.get("tool_call_id") or ""
        if raw_id:
            tc_id = raw_id
            is_new_lineage = tc_id not in self._seen_subagent_ids
            if is_new_lineage:
                self._add_bounded_id(self._seen_subagent_ids, tc_id, "subagent_id_evictions")
                self._subagent_total += 1
        else:
            self._subagent_seq += 1
            tc_id = f"subagent-{self._subagent_seq}"
            is_new_lineage = True
            self._subagent_total += 1
        rec = self._subagents.get(tc_id)
        if rec is None:
            if len(self._subagents) >= self._max_items:
                if is_new_lineage:
                    self._omitted["subagents"] = self._omitted.get("subagents", 0) + 1
                return
            rec = {
                "tool_call_id": raw_id, "parent_tool_call_id": entry.get("parent_tool_call_id"),
                "agent_name": entry.get("agent_name") or "", "agent_display_name": entry.get("agent_display_name") or "",
                "agent_type": entry.get("agent_type") or "", "model": entry.get("model"),
                "execution_mode": entry.get("execution_mode"), "started_turn": None, "completed_turn": None,
                "started_at": None, "completed_at": None, "status": "unknown", "duration_ms": None,
                "total_tokens": None, "total_tool_calls": None, "error": None,
            }
            self._subagents[tc_id] = rec
        for key in ("parent_tool_call_id", "agent_name", "agent_display_name"):
            if entry.get(key) and not rec[key]:
                rec[key] = entry[key]
        if entry.get("model"):
            rec["model"] = entry["model"]
        ev, ts = entry.get("event"), entry.get("timestamp") or None
        if ev == "started":
            rec["started_turn"], rec["started_at"] = turn_index, ts
            for key in ("agent_type", "execution_mode"):
                if entry.get(key):
                    rec[key] = entry[key]
            if rec["status"] == "unknown":
                rec["status"] = "running"
        elif ev in ("completed", "failed"):
            rec["completed_turn"], rec["completed_at"] = turn_index, ts
            if ev == "completed":
                rec["status"] = "cancelled" if entry.get("cancelled") else "completed"
                for key in ("total_tokens", "total_tool_calls"):
                    if entry.get(key) is not None:
                        rec[key] = entry[key]
            else:
                rec["status"] = "failed"
                if entry.get("error"):
                    rec["error"] = entry["error"]
            dur = entry.get("duration_ms")
            rec["duration_ms"] = _duration_ms(rec["started_at"], ts) if (dur is None and rec["started_at"] and ts) else dur

    def _record_marker(self, marker: dict[str, Any], turn_index: int) -> None:
        mtype = marker.get("type", "")
        body: dict[str, Any] = {"turn": turn_index, **{k: v for k, v in marker.items() if k != "type"}}
        body["timestamp"] = body.get("timestamp") or ""
        if mtype == "skill.invoked":
            self._skill_total += 1
            body["name"] = body.get("name") or ""
            self._append_bounded("skills", self._skills, body)
        elif mtype == "instruction.update":
            self._instruction_total += 1
            body.setdefault("content_chars", 0)
            self._append_bounded("instruction_updates", self._instruction_updates, body)
        elif mtype in ("session.compaction_start", "session.compaction_complete"):
            is_start = mtype.endswith("_start")
            body["event"] = "start" if is_start else "complete"
            aid = body.get("attempt_id")
            if aid:
                if is_start:
                    if aid not in self._compaction_done_ids and aid not in self._compaction_pending_ids:
                        self._add_bounded_id(self._compaction_pending_ids, aid, "compaction_id_evictions")
                        self._compaction_pending_total += 1
                else:
                    if aid in self._compaction_pending_ids:
                        del self._compaction_pending_ids[aid]
                        self._compaction_pending_total = max(0, self._compaction_pending_total - 1)
                    if aid not in self._compaction_done_ids:
                        self._add_bounded_id(self._compaction_done_ids, aid, "compaction_id_evictions")
                        self._compaction_done_total += 1
            elif is_start:
                self._compaction_anon_pending += 1
            else:
                self._compaction_anon_pending = max(0, self._compaction_anon_pending - 1)
                self._compaction_anon_done += 1
            self._append_bounded("compactions", self._compactions, body)
        elif mtype == "session.context_cleared":
            self._clear_total += 1
            body["has_initial_message"] = bool(body.get("has_initial_message"))
            self._append_bounded("context_clears", self._context_clears, body)

    def _flush_streak(self, *, recovered: bool) -> None:
        streak = self._active_streak
        self._active_streak = None
        if streak is not None and streak["length"] >= 2:
            self._streak_count += 1
            if streak["length"] > self._max_streak:
                self._max_streak = streak["length"]
            streak["recovered"] = recovered
            self._append_bounded("retry_streaks", self._retry_streaks, streak)

    def add_pre_turn_events(
        self, markers: Iterable[dict[str, Any]] | None = None, subagents: Iterable[dict[str, Any]] | None = None,
    ) -> None:
        """Record pre-turn markers and subagents (turn 0) in chronological order."""
        for sub in subagents or ():
            self._record_subagent(sub, 0)
        for marker in markers or ():
            self._record_marker(marker, 0)

    def add_pre_turn(
        self, markers: Iterable[dict[str, Any]] | None = None, subagents: Iterable[dict[str, Any]] | None = None,
        usage: dict[str, Any] | None = None, late_usage_delta: dict[str, Any] | None = None,
        late_model_deltas: dict[str, dict[str, Any]] | None = None, usage_dedup_evictions: int = 0,
    ) -> None:
        """Record pre-turn events/usage and any bounded cross-turn usage deltas."""
        self.add_pre_turn_events(markers, subagents)
        self._record_usage(usage)
        self._apply_late_usage(late_usage_delta, late_model_deltas, usage_dedup_evictions)

    def add_turn(self, turn: dict[str, Any], index: int, *, segment_name: str | None = None) -> None:
        self._turn_total += 1
        ts = turn.get("timestamp") or ""
        if ts:
            self._first_turn_ts = self._first_turn_ts or ts
            self._last_turn_ts = ts
        if segment_name is not None:
            if self._segments and self._segments[-1]["file"] == segment_name:
                self._segments[-1]["end_turn"] = index
                self._segments[-1]["turns"] += 1
            else:
                self._segments.append({"file": segment_name, "start_turn": index, "end_turn": index, "turns": 1})

        usage = turn.get("usage")
        self._record_usage(usage)

        turn_tool_dur: int | None = None
        turn_measured_tools = turn_failed = turn_max_streak = 0
        tool_calls = turn.get("tool_calls", [])
        ordered_tools = sorted(
            enumerate(tool_calls),
            key=lambda pair: (pair[1].get("completion_seq") is None, pair[1].get("completion_seq") or 0, pair[0]),
        )
        for _, tc in ordered_tools:
            self._total_tool_calls += 1
            tname = tc.get("tool") or ""
            tstat = self._tools.setdefault(
                tname, {"calls": 0, "failures": 0, "measured_duration_calls": 0, "total_duration_ms": None, "max_duration_ms": None},
            )
            tstat["calls"] += 1
            dur = tc.get("duration_ms")
            if dur is not None:
                tstat["measured_duration_calls"] += 1
                tstat["total_duration_ms"] = (tstat["total_duration_ms"] or 0) + dur
                tstat["max_duration_ms"] = dur if tstat["max_duration_ms"] is None else max(tstat["max_duration_ms"], dur)
                self._tool_duration_ms = (self._tool_duration_ms or 0) + dur
                self._measured_tool_calls += 1
                turn_tool_dur = (turn_tool_dur or 0) + dur
                turn_measured_tools += 1

            success = tc.get("success")
            if success is False:
                self._failed_tool_calls += 1
                turn_failed += 1
                tstat["failures"] += 1
                if self._active_streak is not None and self._active_streak["tool"] == tname:
                    self._active_streak["length"] += 1
                    self._active_streak["end_turn"] = index
                    if len(self._active_streak["tool_call_ids"]) < DEFAULT_MAX_STREAK_IDS:
                        self._active_streak["tool_call_ids"].append(tc.get("id", ""))
                else:
                    self._flush_streak(recovered=False)
                    self._active_streak = {
                        "tool": tname, "length": 1, "start_turn": index, "end_turn": index,
                        "recovered": False, "tool_call_ids": [tc.get("id", "")],
                    }
                streak_len = tc.get("retry_streak")
                if streak_len is None and self._active_streak["length"] >= 2:
                    streak_len = self._active_streak["length"]
                if streak_len and streak_len > turn_max_streak:
                    turn_max_streak = streak_len
                err_preview = tc.get("error") or tc.get("result") or ""
                failed_entry: dict[str, Any] = {
                    "turn": index, "id": tc.get("id", ""), "tool": tname,
                    "args": truncate(redact(str(tc.get("args", ""))), 160),
                    "duration_ms": dur, "retry_streak": streak_len,
                    "error": truncate(redact(str(err_preview)), 200) if err_preview else None,
                }
                if segment_name is not None:
                    failed_entry["segment"] = segment_name
                self._append_bounded("failed_tools", self._failed_tools, failed_entry)
            elif success is True and self._active_streak is not None:
                self._flush_streak(recovered=(self._active_streak["tool"] == tname))

        subagents = turn.get("subagents", [])
        for sub in subagents:
            self._record_subagent(sub, index)
        markers = turn.get("markers", [])
        marker_types = [m["type"] for m in markers if m.get("type")]
        for marker in markers:
            self._record_marker(marker, index)

        turn_summary: dict[str, Any] = {
            "turn": index, "timestamp": ts,
            "models": list(usage["models"]) if usage else [],
            "api_calls": usage["api_calls"] if usage else 0,
            **{f: (usage[f] if usage else None) for f in _USAGE_SUM_FIELDS},
            "measured_calls": dict(usage["measured_calls"]) if usage else {f: 0 for f in _USAGE_SUM_FIELDS},
            "usage_conflicts": usage["conflicts"] if usage else 0,
            "tool_calls": len(tool_calls), "failed_tool_calls": turn_failed,
            "measured_tool_duration_calls": turn_measured_tools,
            "tool_duration_ms": turn_tool_dur, "max_retry_streak": turn_max_streak,
            "subagents": len(subagents), "markers": marker_types,
        }
        if segment_name is not None:
            turn_summary["segment"] = segment_name
        self._append_bounded("turns", self._turns, turn_summary)

    def build(
        self, workspace: dict[str, str], session_start: dict[str, Any],
        checkpoints: list[dict[str, str]], snapshots: list[dict[str, Any]],
        cutoff_time: str | None, since_time: str | None = None, *,
        first_timestamp: str | None = None, last_timestamp: str | None = None,
    ) -> dict[str, Any]:
        self._flush_streak(recovered=False)
        start_time = session_start.get("start_time") or workspace.get("created_at") or ""
        api_calls = self._totals["api_calls"]
        in_tok, cache_read = self._totals["input_tokens"], self._totals["cache_read_tokens"]
        measured = self._totals["measured_calls"]
        cache_hit_ratio = (
            round(cache_read / max(in_tok, cache_read), 4)
            if (api_calls > 0 and measured["input_tokens"] == api_calls and measured["cache_read_tokens"] == api_calls and in_tok and in_tok > 0 and cache_read is not None)
            else None
        )
        wall_start = first_timestamp or self._first_turn_ts or (start_time or None)
        wall_end = last_timestamp or self._last_turn_ts
        wall_ms = _duration_ms(wall_start, wall_end) if (wall_start and wall_end) else None

        comp_done = self._compaction_done_total + self._compaction_anon_done
        comp_pend = self._compaction_pending_total + self._compaction_anon_pending
        subagents_out = [
            {**rec, "duration_ms": _duration_ms(rec["started_at"], rec["completed_at"])}
            if rec["duration_ms"] is None and rec["started_at"] and rec["completed_at"]
            else rec
            for rec in self._subagents.values()
        ]
        return {
            "schema": ANALYTICS_SCHEMA, "schema_version": ANALYTICS_SCHEMA_VERSION, "profile": "analysis",
            "session_id": session_start.get("session_id") or workspace.get("id", "unknown"),
            "start_time": start_time, "since": since_time, "cutoff": cutoff_time,
            "branch": session_start.get("branch") or workspace.get("branch", "unknown"),
            "cwd": session_start.get("cwd") or workspace.get("cwd", "unknown"),
            "cli_version": session_start.get("version", ""),
            "truncation": {
                "max_items": self._max_items,
                "truncated": bool(self._omitted) or bool(self._incomplete),
                "omitted": dict(self._omitted),
                "incomplete_accounting": dict(self._incomplete),
            },
            "summary": {
                "turns": self._turn_total, "api_calls": api_calls, "models": list(self._models_order),
                **{f: self._totals[f] for f in _USAGE_SUM_FIELDS},
                "measured_calls": dict(measured), "usage_conflicts": self._totals["conflicts"],
                "cache_hit_ratio": cache_hit_ratio, "wall_ms": wall_ms,
                "tool_calls": self._total_tool_calls, "failed_tool_calls": self._failed_tool_calls,
                "measured_tool_duration_calls": self._measured_tool_calls, "tool_duration_ms": self._tool_duration_ms,
                "retry_streak_count": self._streak_count, "max_retry_streak": self._max_streak,
                "subagent_count": self._subagent_total, "skill_invocations": self._skill_total,
                "instruction_updates": self._instruction_total, "compactions": comp_done + comp_pend,
                "compactions_completed": comp_done, "compactions_pending": comp_pend,
                "context_clears": self._clear_total, "checkpoints": len(checkpoints), "rewind_snapshots": len(snapshots),
            },
            "models": dict(self._by_model), "segments": list(self._segments), "turns": list(self._turns),
            "tools": dict(self._tools), "failed_tools": list(self._failed_tools), "retry_streaks": list(self._retry_streaks),
            "subagents": subagents_out,
            "skills": sorted(self._skills, key=lambda e: e["turn"]),
            "instruction_updates": sorted(self._instruction_updates, key=lambda e: e["turn"]),
            "compactions": sorted(self._compactions, key=lambda e: e["turn"]),
            "context_clears": sorted(self._context_clears, key=lambda e: e["turn"]),
        }


def format_turn_stats(
    stats: TurnStats, checkpoints: list[dict[str, str]], snapshots: list[dict[str, Any]],
    *, profile: str = DEFAULT_PROFILE, analytics: dict[str, Any] | None = None,
) -> list[str]:
    """Render session stats from precomputed turn counts."""
    validate_profile(profile)
    parts: list[str] = [
        "## Session Stats\n", f"- **Turns:** {stats.turns}", f"- **Tool calls:** {stats.tool_calls}",
    ]
    if stats.failed_tool_calls:
        parts.append(f"- **Failed tool calls:** {stats.failed_tool_calls}")
    parts.extend((f"- **Checkpoints:** {len(checkpoints)}", f"- **Rewind snapshots:** {len(snapshots)}"))
    if profile == "analysis" and analytics is not None:
        s = analytics.get("summary", {})
        calls = s.get("api_calls") or 0
        mc = s.get("measured_calls") or {}
        if s.get("models"):
            parts.append(f"- **Models:** {', '.join(f'`{m}`' for m in s['models'])}")
        if calls:
            tok = [
                f"{lbl}={_fmt_measured(s[k], mc.get(k, calls), calls)}"
                for lbl, k in _TOKEN_LABELS
                if s.get(k) is not None and (lbl in ("in", "out") or s[k] > 0 or mc.get(k, 0) > 0)
            ]
            parts.append(f"- **API calls:** {calls}" + (f" ({', '.join(tok)})" if tok else ""))
        for label, key, suffix in (("Total API time", "api_ms", "ms"), ("Total nano AIU", "nano_aiu", "")):
            if s.get(key) is not None:
                parts.append(f"- **{label}:** {_fmt_measured(s[key], mc.get(key, calls), calls, suffix)}")
        if s.get("tool_duration_ms") is not None:
            t_total = s.get("tool_calls") or stats.tool_calls
            t_meas = s.get("measured_tool_duration_calls", t_total)
            parts.append(f"- **Total tool duration:** {_fmt_measured(s['tool_duration_ms'], t_meas, t_total, 'ms')}")
        if s.get("retry_streak_count"):
            parts.append(f"- **Retry streaks:** {s['retry_streak_count']} (max={s['max_retry_streak']})")
        for label, key in (
            ("Subagents", "subagent_count"), ("Skills invoked", "skill_invocations"),
            ("Instruction updates", "instruction_updates"), ("Compactions", "compactions"),
            ("Context clears", "context_clears"),
        ):
            if s.get(key):
                parts.append(f"- **{label}:** {s[key]}")
    parts.append("")
    return parts


def _format_usage_line(usage: dict[str, Any]) -> str:
    calls = usage["api_calls"]
    mc = usage.get("measured_calls") or {}
    bits = ["model=" + ",".join(f"`{m}`" for m in usage["models"])] if usage.get("models") else []
    bits.append(f"calls={calls}")
    tok = [
        f"{lbl}:{_fmt_measured(usage[k], mc.get(k, calls), calls)}"
        for lbl, k in _TOKEN_LABELS
        if usage.get(k) is not None and (lbl in ("in", "out") or usage[k] > 0)
    ]
    if tok:
        bits.append("tokens=" + " ".join(tok))
    for key in ("api_ms", "nano_aiu"):
        if usage.get(key) is not None:
            val_s = f"{usage[key]}" + (f" (partial {mc[key]}/{calls})" if 0 < mc.get(key, calls) < calls else "")
            bits.append(f"{key}={val_s}")
    return f"*Usage: {' | '.join(bits)}*\n"


def _kv_details(item: dict[str, Any], fields: tuple[tuple[str, str], ...]) -> list[str]:
    return [f"{label}={item[key]}" for label, key in fields if item.get(key)]


def _format_marker_line(marker: dict[str, Any]) -> str:
    mtype = marker.get("type", "")
    if mtype == "skill.invoked":
        detail = _kv_details(marker, (("plugin", "plugin_name"), ("source", "source"), ("trigger", "trigger")))
        return f"- `[skill.invoked]` `{marker.get('name', '')}`" + (f" ({', '.join(detail)})" if detail else "")
    if mtype == "instruction.update":
        detail = _kv_details(marker, (("authority", "authority"), ("boundary", "boundary"), ("lifetime", "lifetime")))
        detail.append(f"chars={marker.get('content_chars', 0)}")
        return f"- `[instruction.update]` `{marker.get('name') or 'unnamed'}` ({', '.join(detail)})"
    if mtype == "session.compaction_start":
        detail = _kv_details(marker, (("trigger", "trigger"),))
        cur, lim = marker.get("current_tokens"), marker.get("token_limit")
        if cur is not None:
            detail.append(f"tokens={cur:,}/{lim:,}" if lim is not None else f"tokens={cur:,}")
        return f"- `[compaction.start]` {' '.join(detail)}".rstrip()
    if mtype == "session.compaction_complete":
        detail = [f"outcome={marker['outcome']}"] if marker.get("outcome") else (
            [f"success={marker['success']}"] if marker.get("success") is not None else []
        )
        pre, post, rem = marker.get("pre_tokens"), marker.get("post_tokens"), marker.get("tokens_removed")
        if pre is not None and post is not None:
            detail.append(f"tokens={pre:,}->{post:,}" + (f" (-{rem:,})" if rem is not None else ""))
        if marker.get("messages_removed") is not None:
            detail.append(f"messages_removed={marker['messages_removed']}")
        if marker.get("duration_ms") is not None:
            detail.append(f"duration={marker['duration_ms']}ms")
        return f"- `[compaction.complete]` {' '.join(detail)}".rstrip()
    if mtype == "session.context_cleared":
        detail = [f"messages_cleared={marker['messages_cleared']}"] if marker.get("messages_cleared") is not None else []
        if marker.get("has_initial_message"):
            detail.append("has_initial_message=true")
        return f"- `[context_cleared]` {' '.join(detail)}".rstrip()
    return f"- `[{mtype}]`"


def _format_subagent_line(entry: dict[str, Any]) -> str:
    ev = entry.get("event", "")
    name = entry.get("agent_name") or entry.get("agent_display_name") or "subagent"
    detail = [
        f"{lbl}=`{entry[k]}`"
        for lbl, k in (("id", "tool_call_id"), ("parent", "parent_tool_call_id"), ("model", "model"))
        if entry.get(k)
    ]
    if ev == "started":
        detail.extend(_kv_details(entry, (("type", "agent_type"), ("mode", "execution_mode"))))
    elif ev == "completed":
        if entry.get("cancelled"):
            detail.append("cancelled=true")
        for fmt, k in (("duration={}ms", "duration_ms"), ("tokens={:,}", "total_tokens"), ("tools={}", "total_tool_calls")):
            if entry.get(k) is not None:
                detail.append(fmt.format(entry[k]))
    elif ev == "failed":
        if entry.get("duration_ms") is not None:
            detail.append(f"duration={entry['duration_ms']}ms")
        if entry.get("error"):
            detail.append(f"error={entry['error']}")
    return f"- `[subagent.{ev}]` `{name}`" + (f" ({', '.join(detail)})" if detail else "")


def format_turn(turn: dict[str, Any], index: int, *, profile: str = DEFAULT_PROFILE) -> str:
    """Render a single turn as a Markdown string."""
    validate_profile(profile)
    analysis = profile == "analysis"
    parts: list[str] = [f"### Turn {index}"]
    if turn.get("timestamp"):
        parts.append(f"*{fmt_ts(turn['timestamp'])}*\n")
    if analysis and (usage := turn.get("usage")) and usage.get("api_calls"):
        parts.append(_format_usage_line(usage))
    if user_msg := turn.get("user_message", "").strip():
        parts.extend(("**User:**\n", user_msg, ""))
    for msg in turn.get("assistant_messages", []):
        if stripped := msg.strip():
            parts.extend(("**Assistant:**\n", stripped, ""))
    if analysis:
        for heading, key, fn in (
            ("**Markers:**\n", "markers", _format_marker_line),
            ("**Subagents:**\n", "subagents", _format_subagent_line),
        ):
            if items := turn.get(key):
                parts.append(heading)
                parts.extend(fn(item) for item in items)
                parts.append("")
    tool_calls = turn.get("tool_calls", [])
    if tool_calls:
        parts.append("**Tool usage:**\n")
        for tc in tool_calls:
            if analysis:
                status = "✓" if tc.get("success") is True else ("✗ FAILED" if tc.get("success") is False else "?")
                badge = f"{status} {tc['duration_ms']}ms" if tc.get("duration_ms") is not None else status
                extra = (
                    (f" [RETRY-STREAK x{tc['retry_streak']}]" if (tc.get("retry_streak") or 0) >= 2 else "")
                    + (f" [RECOVERED after {tc['recovered_after_failures']} failures]" if (tc.get("recovered_after_failures") or 0) >= 2 else "")
                )
                parts.append(f"- `{tc['tool']}` [{badge}]{extra} — {tc.get('args', '')}")
            else:
                status = "✓" if tc.get("success") else ("✗" if tc.get("success") is False else "?")
                parts.append(f"- `{tc['tool']}` [{status}] — {tc.get('args', '')}")
            result = tc.get("result")
            err = tc.get("error") if analysis else None
            if tc.get("success") is False and (result or err):
                body = f"{err}\n{result}" if (analysis and err and result and err not in result) else (result or err)
                parts.append(f"  ```\n  {body}\n  ```")
            elif result and len(result) > 20:
                parts.extend(("  <details><summary>Result preview</summary>\n", f"  ```\n  {result}\n  ```", "  </details>"))
        parts.append("")
    return "\n".join(parts)


def _meta_getter(source: Any | None) -> Callable[[str], Any] | None:
    if source is None:
        return None
    if isinstance(source, dict):
        meta = source["analysis_meta"] if isinstance(source.get("analysis_meta"), dict) else source
        return meta.get
    return lambda k: getattr(source, k, None)


def _apply_pre_turn_once(collector: AnalysisCollector, source: Any | None, applied: bool) -> bool:
    if applied:
        return True
    getter = _meta_getter(source)
    if getter is not None:
        collector.add_pre_turn_events(getter("pre_turn_markers"), getter("pre_turn_subagents"))
    return True


def _apply_stream_meta(
    collector: AnalysisCollector, source: Any | None, *, pre_events_applied: bool = False,
) -> tuple[str | None, str | None]:
    getter = _meta_getter(source)
    if getter is None:
        return None, None
    pre_m = None if pre_events_applied else getter("pre_turn_markers")
    pre_s = None if pre_events_applied else getter("pre_turn_subagents")
    pre_u, late_d, late_m = getter("pre_turn_usage"), getter("late_usage_delta"), getter("late_model_deltas")
    evictions = int(getter("usage_dedup_evictions") or 0)
    if pre_m or pre_s or pre_u or late_d or late_m or evictions:
        collector.add_pre_turn(pre_m, pre_s, pre_u, late_d, late_m, evictions)
    return getter("first_timestamp"), getter("last_timestamp")


def _finalize_analytics(
    collector: AnalysisCollector, workspace: dict[str, str], session_start: dict[str, Any],
    checkpoints: list[dict[str, str]], snapshots: list[dict[str, Any]],
    cutoff_time: str | None, since_time: str | None, source: Any | None, *, pre_events_applied: bool = False,
) -> dict[str, Any]:
    first_ts, last_ts = _apply_stream_meta(collector, source, pre_events_applied=pre_events_applied)
    return collector.build(
        workspace, session_start, checkpoints, snapshots, cutoff_time, since_time,
        first_timestamp=first_ts, last_timestamp=last_ts,
    )


def format_digest(
    workspace: dict[str, str], session_start: dict[str, Any],
    checkpoints: list[dict[str, str]], turns: Iterable[dict[str, Any]],
    snapshots: list[dict[str, Any]], cutoff_time: str | None,
    max_total: int, since_time: str | None = None, *,
    profile: str = DEFAULT_PROFILE, meta_source: Any | None = None,
) -> str:
    """Render the full digest as a single string (stdout mode)."""
    validate_profile(profile)
    stats = TurnStats()
    collector = AnalysisCollector(max_items=0) if profile == "analysis" else None
    source = meta_source if meta_source is not None else turns
    pre_applied = False
    turn_texts: list[str] = []
    turn_chars = 0
    for i, turn in enumerate(turns, 1):
        stats.add(turn)
        if collector is not None:
            pre_applied = _apply_pre_turn_once(collector, source, pre_applied)
            collector.add_turn(turn, i)
        if max_total < 0 or turn_chars <= max_total:
            text = format_turn(turn, i, profile=profile)
            turn_texts.append(text)
            turn_chars += len(text) + 1
    truncated_early = max_total >= 0 and turn_chars > max_total

    analytics_data = (
        _finalize_analytics(
            collector, workspace, session_start, checkpoints, snapshots,
            cutoff_time, since_time, source, pre_events_applied=pre_applied,
        )
        if collector is not None else None
    )
    parts = [
        *format_metadata(workspace, session_start, cutoff_time, since_time, profile=profile),
        *format_checkpoints(checkpoints), "## Conversation Transcript\n",
    ]
    if checkpoints:
        parts.extend((
            "*Note: Checkpoints above cover earlier work. The transcript",
            "below includes the full session for completeness, but checkpoint",
            "content is authoritative for the periods they cover.*\n",
        ))
    parts.extend(turn_texts)
    if not truncated_early:
        parts.extend(format_turn_stats(stats, checkpoints, snapshots, profile=profile, analytics=analytics_data))
    output = "\n".join(parts)
    return output[:max_total] + f"\n\n... [digest truncated at {max_total} chars]" if len(output) > max_total else output


def write_segments(
    workspace: dict[str, str], session_start: dict[str, Any],
    checkpoints: list[dict[str, str]], turns: Iterable[dict[str, Any]],
    snapshots: list[dict[str, Any]], cutoff_time: str | None,
    output_dir: Path, segment_size: int, max_tool_output: int,
    since_time: str | None = None, *,
    profile: str = DEFAULT_PROFILE, meta_source: Any | None = None,
    analytics_out: list[dict[str, Any]] | None = None,
    max_analytics_items: int = DEFAULT_MAX_ANALYTICS_ITEMS,
) -> list[str]:
    """Write segmented digest files (``00-context.md``, optional ``00-analytics.json``, ``NN-turns.md``)."""
    validate_profile(profile)
    analysis = profile == "analysis"
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = TurnStats()
    collector = AnalysisCollector(max_items=max_analytics_items) if analysis else None
    source = meta_source if meta_source is not None else turns
    pre_applied = False
    segment_names: list[str] = []
    seg_fh: TextIO | None = None
    seg_chars = 0
    ctx_file, analytics_file = output_dir / DIGEST_CONTEXT_FILE, output_dir / DIGEST_ANALYTICS_FILE

    try:
        for i, turn in enumerate(turns, 1):
            stats.add(turn)
            turn_text = format_turn(turn, i, profile=profile)
            turn_len = len(turn_text)
            if seg_fh is not None and seg_chars + turn_len > segment_size:
                seg_fh.close()
                seg_fh = None
            if seg_fh is None:
                seg_num = len(segment_names) + 1
                fname = f"{seg_num:02d}-turns.md"
                seg_fh = open(output_dir / fname, "w", encoding="utf-8")
                segment_names.append(fname)
                seg_fh.write(f"# Transcript Segment {seg_num}\n\n")
                seg_chars = 0
            else:
                seg_fh.write("\n")
            seg_fh.write(turn_text)
            seg_chars += turn_len
            if collector is not None:
                pre_applied = _apply_pre_turn_once(collector, source, pre_applied)
                collector.add_turn(turn, i, segment_name=segment_names[-1])

        if seg_fh is not None:
            seg_fh.close()
            seg_fh = None

        analytics_data: dict[str, Any] | None = None
        if collector is not None:
            analytics_data = _finalize_analytics(
                collector, workspace, session_start, checkpoints, snapshots,
                cutoff_time, since_time, source, pre_events_applied=pre_applied,
            )
            with open(analytics_file, "w", encoding="utf-8") as afh:
                json.dump(analytics_data, afh, indent=2, ensure_ascii=False)
                afh.write("\n")
            if analytics_out is not None:
                analytics_out.append(analytics_data)

        ctx_parts = [
            *format_metadata(workspace, session_start, cutoff_time, since_time, profile=profile),
            *format_checkpoints(checkpoints),
            *format_turn_stats(stats, checkpoints, snapshots, profile=profile, analytics=analytics_data),
            "## Segment Inventory\n",
            f"The conversation transcript ({stats.turns} turns) has been split",
            "into numbered segment files in this directory. Each segment",
            "contains a consecutive batch of turns. Read them in order to",
            "reconstruct the full session.\n",
        ]
        if analysis:
            ctx_parts.append(
                f"Structured per-turn usage, tool failures/retry streaks, subagent lineage, "
                f"and lifecycle markers are also summarized in `{DIGEST_ANALYTICS_FILE}`.\n"
            )
        ctx_file.write_text("\n".join(ctx_parts), encoding="utf-8")
    except BaseException:
        unfinished = [ctx_file, analytics_file] if analysis else [ctx_file]
        if seg_fh is not None:
            with contextlib.suppress(OSError):
                seg_fh.close()
            unfinished.append(output_dir / segment_names.pop())
        for path in unfinished:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        if segment_names:
            print(
                f"collate: interrupted; kept {len(segment_names)} completed segment(s) in "
                f"{output_dir}; digest incomplete (no 00-context.md)",
                file=sys.stderr,
            )
        raise

    return [DIGEST_CONTEXT_FILE, DIGEST_ANALYTICS_FILE, *segment_names] if analysis else [DIGEST_CONTEXT_FILE, *segment_names]


TurnObserver = Callable[[dict[str, Any]], None]
StreamFactory = Callable[..., TurnStream]


@dataclass
class SessionDigest:
    """A collated session digest and the artifacts it was rendered from."""

    session_dir: Path
    output_dir: Path
    files: list[str]
    workspace: dict[str, str]
    session_start: dict[str, Any]
    checkpoints: list[dict[str, str]]
    snapshots: list[dict[str, Any]]
    stats: TurnStats
    turn_count: int
    profile: str = DEFAULT_PROFILE
    analytics: dict[str, Any] | None = None


def clear_digest_dir(output_dir: Path) -> None:
    """Remove a previous run's digest files (``*.md``, ``00-analytics.json``, ``manifest.yaml``)."""
    if not output_dir.is_dir():
        return
    for f in output_dir.iterdir():
        if f.is_file() and (f.name.endswith(".md") or f.name in ("manifest.yaml", DIGEST_ANALYTICS_FILE)):
            f.unlink()


def _create_stream(
    stream_factory: StreamFactory, session_dir: Path, cutoff: str | None,
    max_tool_output: int, since: str | None, profile: str,
) -> TurnStream:
    if profile == DEFAULT_PROFILE:
        return stream_factory(session_dir, cutoff, max_tool_output, since=since)
    return stream_factory(session_dir, cutoff, max_tool_output, since=since, profile=profile)


def build_session_digest(
    session_dir: Path, output_dir: Path, *,
    since: str | None = None, cutoff: str | None = None,
    segment_size: int = DEFAULT_SEGMENT_SIZE, max_tool_output: int = DEFAULT_MAX_TOOL_OUTPUT,
    clean: bool = True, on_turn: TurnObserver | None = None,
    stream_factory: StreamFactory = TurnStream, profile: str = DEFAULT_PROFILE,
    max_analytics_items: int = DEFAULT_MAX_ANALYTICS_ITEMS,
) -> SessionDigest:
    """Collate ``session_dir`` into a segmented digest under ``output_dir``."""
    validate_profile(profile)
    if clean:
        clear_digest_dir(output_dir)
    workspace = read_workspace(session_dir)
    checkpoints = read_checkpoints(session_dir)
    snapshots = read_rewind_index(session_dir)
    stream = _create_stream(stream_factory, session_dir, cutoff, max_tool_output, since, profile)
    stats = TurnStats()

    def _counted() -> Iterator[dict[str, Any]]:
        for turn in stream:
            stats.add(turn)
            if on_turn is not None:
                on_turn(turn)
            yield turn

    captured: list[dict[str, Any]] = []
    files = write_segments(
        workspace, stream.session_start, checkpoints, _counted(), snapshots,
        cutoff, output_dir, segment_size, max_tool_output, since,
        profile=profile, meta_source=stream, analytics_out=captured,
        max_analytics_items=max_analytics_items,
    )
    return SessionDigest(
        session_dir=session_dir, output_dir=output_dir, files=files,
        workspace=workspace, session_start=stream.session_start,
        checkpoints=checkpoints, snapshots=snapshots, stats=stats,
        turn_count=stream.turn_count, profile=profile,
        analytics=captured[0] if captured else None,
    )


def render_session_digest(
    session_dir: Path, *,
    since: str | None = None, cutoff: str | None = None,
    max_tool_output: int = DEFAULT_MAX_TOOL_OUTPUT, max_total: int = DEFAULT_MAX_TOTAL,
    stream_factory: StreamFactory = TurnStream, profile: str = DEFAULT_PROFILE,
) -> str:
    """Render ``session_dir`` as one digest string, bounded by ``max_total``."""
    validate_profile(profile)
    stream = _create_stream(stream_factory, session_dir, cutoff, max_tool_output, since, profile)
    return format_digest(
        read_workspace(session_dir), stream.session_start, read_checkpoints(session_dir),
        stream, read_rewind_index(session_dir), cutoff, max_total, since,
        profile=profile, meta_source=stream,
    )
