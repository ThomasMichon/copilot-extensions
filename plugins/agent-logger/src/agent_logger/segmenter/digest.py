"""Session digest engine -- turn a session's ``events.jsonl`` into Markdown.

This is the reusable core shared by every consumer that needs a readable
rendering of one Copilot session: ``collate-session`` (the digest fed to the
``session-log-writer`` charter), ``ramp-up-session`` (the takeover brief fed to
the ``session-rampup`` charter), and any future summarizing charter. The
engine owns only the mechanical conversion -- reading session artifacts,
streaming turns, and rendering/segmenting Markdown. What a summarizing agent
does with the result (a session log, a takeover briefing, ...) is its own
charter layered on top; store placement and manifests stay with the caller.

Public surface:

- :func:`build_session_digest` -- collate a session into a segmented digest
  directory (``00-context.md`` + ``NN-turns.md``) and return a
  :class:`SessionDigest` describing it, optionally observing each turn so a
  charter can keep its own view (a tail, counts) without a second pass.
- :func:`render_session_digest` -- the same digest as one bounded string.
- Readers (:func:`read_workspace`, :func:`read_checkpoints`,
  :func:`read_rewind_index`) and section renderers (:func:`format_metadata`,
  :func:`format_checkpoints`, :func:`format_turn_stats`, :func:`format_turn`)
  so a charter can compose its own document from the same building blocks.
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

from agent_logger.segmenter.turn_stream import (
    DEFAULT_PROFILE,
    TurnStream,
    _duration_ms,
    truncate,
    validate_profile,
)

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_MAX_TOOL_OUTPUT = 600      # chars per tool result body
DEFAULT_MAX_TOTAL = 120_000        # overall output budget (~30k tokens)
DEFAULT_SEGMENT_SIZE = 80_000      # ~20k tokens per segment file

DIGEST_CONTEXT_FILE = "00-context.md"
DIGEST_ANALYTICS_FILE = "00-analytics.json"
ANALYTICS_SCHEMA = "agent-logger.analysis-digest"
ANALYTICS_SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def fmt_ts(iso: str | None) -> str:
    """Format an ISO timestamp to a readable form."""
    if not iso:
        return "unknown"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return iso


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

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
        if f.name == "index.md" or not f.suffix == ".md":
            continue
        try:
            results.append({
                "filename": f.name,
                "content": f.read_text(encoding="utf-8"),
            })
        except Exception:
            pass
    return results


def read_rewind_index(session_dir: Path) -> list[dict[str, Any]]:
    """Read rewind-snapshots/index.json for per-turn metadata."""
    idx_file = session_dir / "rewind-snapshots" / "index.json"
    if not idx_file.exists():
        return []
    try:
        data = json.loads(idx_file.read_text(encoding="utf-8"))
        snapshots: list[dict[str, Any]] = data.get("snapshots", [])
        return snapshots
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Output formatters
# ---------------------------------------------------------------------------

def format_metadata(
    workspace: dict[str, str],
    session_start: dict[str, Any],
    cutoff_time: str | None,
    since_time: str | None = None,
    *,
    profile: str = DEFAULT_PROFILE,
) -> list[str]:
    """Render the metadata block as lines."""
    validate_profile(profile)
    parts: list[str] = []
    sid = session_start.get("session_id") or workspace.get("id", "unknown")
    parts.append("# Session Digest\n")
    parts.append("## Metadata\n")
    parts.append(f"- **Session ID:** `{sid}`")
    if profile != DEFAULT_PROFILE:
        parts.append(f"- **Profile:** {profile}")
    _start = fmt_ts(session_start.get("start_time") or workspace.get("created_at"))
    parts.append(f"- **Session start:** {_start}")
    if since_time:
        parts.append(f"- **Digest since:** {fmt_ts(since_time)}")
    if cutoff_time:
        parts.append(f"- **Digest cutoff:** {fmt_ts(cutoff_time)}")
    _branch = session_start.get("branch") or workspace.get("branch", "unknown")
    parts.append(f"- **Branch:** {_branch}")
    _cwd = session_start.get("cwd") or workspace.get("cwd", "unknown")
    parts.append(f"- **Working dir:** {_cwd}")
    head = session_start.get("head_commit", "")
    if head:
        parts.append(f"- **Head commit:** `{head[:12]}`")
    summary = workspace.get("summary", "")
    if summary:
        parts.append(f"- **Auto-summary:** {summary}")
    cli_ver = session_start.get("version", "")
    if cli_ver:
        parts.append(f"- **CLI version:** {cli_ver}")
    parts.append("")
    return parts


def format_checkpoints(checkpoints: list[dict[str, str]]) -> list[str]:
    """Render checkpoints as lines."""
    if not checkpoints:
        return []
    parts: list[str] = []
    parts.append("## Checkpoints (pre-compaction summaries)\n")
    parts.append("These are curated summaries written by the CLI before context")
    parts.append("compaction. They capture work done up to that point.\n")
    for i, cp in enumerate(checkpoints, 1):
        parts.append(f"### Checkpoint {i}: {cp['filename']}\n")
        parts.append(cp["content"])
        parts.append("")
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
        self.failed_tool_calls += sum(
            1 for tc in tool_calls if tc.get("success") is False
        )

    @classmethod
    def of(cls, turns: Iterable[dict[str, Any]]) -> TurnStats:
        stats = cls()
        for turn in turns:
            stats.add(turn)
        return stats


def _new_model_summary() -> dict[str, Any]:
    return {
        "api_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "api_ms": None,
        "nano_aiu": None,
    }


def _merge_usage_summary(dest: dict[str, Any], src: dict[str, Any]) -> None:
    dest["api_calls"] += src.get("api_calls", 0)
    for field in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
    ):
        dest[field] += src.get(field, 0)
    api_ms = src.get("api_ms")
    if api_ms is not None:
        dest["api_ms"] = (dest["api_ms"] or 0) + api_ms
    nano_aiu = src.get("nano_aiu")
    if nano_aiu is not None:
        dest["nano_aiu"] = (dest["nano_aiu"] or 0) + nano_aiu


class AnalysisCollector:
    """Streaming accumulator for the ``00-analytics.json`` analysis sidecar.

    Retains only compact numeric counters, lineage records, lifecycle markers,
    and truncated failure summaries so memory stays bounded even on large
    transcripts.
    """

    def __init__(self) -> None:
        self._totals = _new_model_summary()
        self._models_order: list[str] = []
        self._by_model: dict[str, dict[str, Any]] = {}
        self._segments: list[dict[str, Any]] = []
        self._turns: list[dict[str, Any]] = []
        self._tools: dict[str, dict[str, Any]] = {}
        self._failed_tools: list[dict[str, Any]] = []
        self._retry_streaks: list[dict[str, Any]] = []
        self._active_streak: dict[str, Any] | None = None
        self._subagents: dict[str, dict[str, Any]] = {}
        self._subagent_seq = 0
        self._skills: list[dict[str, Any]] = []
        self._instruction_updates: list[dict[str, Any]] = []
        self._compactions: list[dict[str, Any]] = []
        self._context_clears: list[dict[str, Any]] = []
        self._total_tool_calls = 0
        self._failed_tool_calls = 0
        self._tool_duration_ms: int | None = None
        self._first_turn_ts: str | None = None
        self._last_turn_ts: str | None = None

    def _record_usage(self, usage: dict[str, Any] | None) -> None:
        if not usage or not usage.get("api_calls"):
            return
        _merge_usage_summary(self._totals, usage)
        for model in usage.get("models", []):
            if model not in self._models_order:
                self._models_order.append(model)
        by_model = usage.get("by_model") or {}
        for model, bucket in by_model.items():
            if model not in self._models_order:
                self._models_order.append(model)
            if model not in self._by_model:
                self._by_model[model] = _new_model_summary()
            _merge_usage_summary(self._by_model[model], bucket)

    def _record_subagent(self, entry: dict[str, Any], turn_index: int) -> None:
        tc_id = entry.get("tool_call_id") or ""
        if not tc_id:
            self._subagent_seq += 1
            tc_id = f"subagent-{self._subagent_seq}"
        rec = self._subagents.get(tc_id)
        if rec is None:
            rec = {
                "tool_call_id": entry.get("tool_call_id") or "",
                "parent_tool_call_id": entry.get("parent_tool_call_id"),
                "agent_name": entry.get("agent_name") or "",
                "agent_display_name": entry.get("agent_display_name") or "",
                "agent_type": entry.get("agent_type") or "",
                "model": entry.get("model"),
                "execution_mode": entry.get("execution_mode"),
                "started_turn": None,
                "completed_turn": None,
                "started_at": None,
                "completed_at": None,
                "status": "unknown",
                "duration_ms": None,
                "total_tokens": None,
                "total_tool_calls": None,
                "error": None,
            }
            self._subagents[tc_id] = rec

        if entry.get("parent_tool_call_id") and not rec["parent_tool_call_id"]:
            rec["parent_tool_call_id"] = entry["parent_tool_call_id"]
        if entry.get("agent_name") and not rec["agent_name"]:
            rec["agent_name"] = entry["agent_name"]
        if entry.get("agent_display_name") and not rec["agent_display_name"]:
            rec["agent_display_name"] = entry["agent_display_name"]
        if entry.get("model"):
            rec["model"] = entry["model"]

        ev = entry.get("event")
        ts = entry.get("timestamp") or None
        if ev == "started":
            rec["started_turn"] = turn_index
            rec["started_at"] = ts
            if entry.get("agent_type"):
                rec["agent_type"] = entry["agent_type"]
            if entry.get("execution_mode"):
                rec["execution_mode"] = entry["execution_mode"]
            if rec["status"] == "unknown":
                rec["status"] = "running"
        elif ev == "completed":
            rec["completed_turn"] = turn_index
            rec["completed_at"] = ts
            rec["status"] = "cancelled" if entry.get("cancelled") else "completed"
            dur = entry.get("duration_ms")
            if dur is None and rec["started_at"] and ts:
                dur = _duration_ms(rec["started_at"], ts)
            rec["duration_ms"] = dur
            if entry.get("total_tokens") is not None:
                rec["total_tokens"] = entry["total_tokens"]
            if entry.get("total_tool_calls") is not None:
                rec["total_tool_calls"] = entry["total_tool_calls"]
        elif ev == "failed":
            rec["completed_turn"] = turn_index
            rec["completed_at"] = ts
            rec["status"] = "failed"
            dur = entry.get("duration_ms")
            if dur is None and rec["started_at"] and ts:
                dur = _duration_ms(rec["started_at"], ts)
            rec["duration_ms"] = dur
            if entry.get("error"):
                rec["error"] = entry["error"]

    def _record_marker(self, marker: dict[str, Any], turn_index: int) -> None:
        mtype = marker.get("type", "")
        if mtype == "skill.invoked":
            self._skills.append({
                "turn": turn_index,
                "timestamp": marker.get("timestamp") or "",
                "name": marker.get("name") or "",
                "plugin_name": marker.get("plugin_name"),
                "source": marker.get("source"),
                "trigger": marker.get("trigger"),
                "model": marker.get("model"),
            })
        elif mtype == "instruction.update":
            self._instruction_updates.append({
                "turn": turn_index,
                "timestamp": marker.get("timestamp") or "",
                "name": marker.get("name"),
                "authority": marker.get("authority"),
                "boundary": marker.get("boundary"),
                "lifetime": marker.get("lifetime"),
                "content_chars": marker.get("content_chars", 0),
            })
        elif mtype == "session.compaction_start":
            self._compactions.append({
                "turn": turn_index,
                "timestamp": marker.get("timestamp") or "",
                "attempt_id": marker.get("attempt_id"),
                "event": "start",
                "trigger": marker.get("trigger"),
                "model": marker.get("model"),
                "current_tokens": marker.get("current_tokens"),
                "token_limit": marker.get("token_limit"),
            })
        elif mtype == "session.compaction_complete":
            self._compactions.append({
                "turn": turn_index,
                "timestamp": marker.get("timestamp") or "",
                "attempt_id": marker.get("attempt_id"),
                "event": "complete",
                "trigger": marker.get("trigger"),
                "success": marker.get("success"),
                "outcome": marker.get("outcome"),
                "pre_tokens": marker.get("pre_tokens"),
                "post_tokens": marker.get("post_tokens"),
                "tokens_removed": marker.get("tokens_removed"),
                "messages_removed": marker.get("messages_removed"),
                "token_limit": marker.get("token_limit"),
                "checkpoint_number": marker.get("checkpoint_number"),
                "duration_ms": marker.get("duration_ms"),
            })
        elif mtype == "session.context_cleared":
            self._context_clears.append({
                "turn": turn_index,
                "timestamp": marker.get("timestamp") or "",
                "messages_cleared": marker.get("messages_cleared"),
                "has_initial_message": bool(marker.get("has_initial_message")),
            })

    def _flush_streak(self, *, recovered: bool) -> None:
        streak = self._active_streak
        self._active_streak = None
        if streak is not None and streak["length"] >= 2:
            streak["recovered"] = recovered
            self._retry_streaks.append(streak)

    def add_pre_turn(
        self,
        markers: Iterable[dict[str, Any]] | None = None,
        subagents: Iterable[dict[str, Any]] | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        """Record events that occurred before Turn 1 (turn index 0)."""
        self._record_usage(usage)
        for sub in subagents or ():
            self._record_subagent(sub, 0)
        for marker in markers or ():
            self._record_marker(marker, 0)

    def add_turn(
        self,
        turn: dict[str, Any],
        index: int,
        *,
        segment_name: str | None = None,
    ) -> None:
        ts = turn.get("timestamp") or ""
        if ts:
            if self._first_turn_ts is None:
                self._first_turn_ts = ts
            self._last_turn_ts = ts

        if segment_name is not None:
            if self._segments and self._segments[-1]["file"] == segment_name:
                self._segments[-1]["end_turn"] = index
                self._segments[-1]["turns"] += 1
            else:
                self._segments.append({
                    "file": segment_name,
                    "start_turn": index,
                    "end_turn": index,
                    "turns": 1,
                })

        usage = turn.get("usage")
        self._record_usage(usage)

        turn_tool_dur: int | None = None
        turn_failed = 0
        turn_max_streak = 0
        tool_calls = turn.get("tool_calls", [])
        for tc in tool_calls:
            self._total_tool_calls += 1
            tname = tc.get("tool") or ""
            tstat = self._tools.get(tname)
            if tstat is None:
                tstat = {
                    "calls": 0,
                    "failures": 0,
                    "total_duration_ms": None,
                    "max_duration_ms": None,
                }
                self._tools[tname] = tstat
            tstat["calls"] += 1

            dur = tc.get("duration_ms")
            if dur is not None:
                tstat["total_duration_ms"] = (tstat["total_duration_ms"] or 0) + dur
                tstat["max_duration_ms"] = (
                    dur if tstat["max_duration_ms"] is None else max(tstat["max_duration_ms"], dur)
                )
                self._tool_duration_ms = (self._tool_duration_ms or 0) + dur
                turn_tool_dur = (turn_tool_dur or 0) + dur

            success = tc.get("success")
            if success is False:
                self._failed_tool_calls += 1
                turn_failed += 1
                tstat["failures"] += 1
                if self._active_streak is not None and self._active_streak["tool"] == tname:
                    self._active_streak["length"] += 1
                    self._active_streak["end_turn"] = index
                    self._active_streak["tool_call_ids"].append(tc.get("id", ""))
                else:
                    self._flush_streak(recovered=False)
                    self._active_streak = {
                        "tool": tname,
                        "length": 1,
                        "start_turn": index,
                        "end_turn": index,
                        "recovered": False,
                        "tool_call_ids": [tc.get("id", "")],
                    }
                streak_len = tc.get("retry_streak")
                if streak_len is None and self._active_streak["length"] >= 2:
                    streak_len = self._active_streak["length"]
                if streak_len and streak_len > turn_max_streak:
                    turn_max_streak = streak_len
                err_preview = tc.get("error") or tc.get("result") or ""
                failed_entry: dict[str, Any] = {
                    "turn": index,
                    "id": tc.get("id", ""),
                    "tool": tname,
                    "args": truncate(str(tc.get("args", "")), 160),
                    "duration_ms": dur,
                    "retry_streak": streak_len,
                    "error": truncate(str(err_preview), 200) if err_preview else None,
                }
                if segment_name is not None:
                    failed_entry["segment"] = segment_name
                self._failed_tools.append(failed_entry)
            elif success is True:
                if self._active_streak is not None:
                    self._flush_streak(recovered=(self._active_streak["tool"] == tname))

        subagents = turn.get("subagents", [])
        for sub in subagents:
            self._record_subagent(sub, index)

        markers = turn.get("markers", [])
        marker_types: list[str] = []
        for marker in markers:
            self._record_marker(marker, index)
            mtype = marker.get("type")
            if mtype:
                marker_types.append(mtype)

        turn_summary: dict[str, Any] = {
            "turn": index,
            "timestamp": ts,
            "models": list(usage["models"]) if usage else [],
            "api_calls": usage["api_calls"] if usage else 0,
            "input_tokens": usage["input_tokens"] if usage else 0,
            "output_tokens": usage["output_tokens"] if usage else 0,
            "cache_read_tokens": usage["cache_read_tokens"] if usage else 0,
            "cache_write_tokens": usage["cache_write_tokens"] if usage else 0,
            "reasoning_tokens": usage["reasoning_tokens"] if usage else 0,
            "api_ms": usage["api_ms"] if usage else None,
            "nano_aiu": usage["nano_aiu"] if usage else None,
            "tool_calls": len(tool_calls),
            "failed_tool_calls": turn_failed,
            "tool_duration_ms": turn_tool_dur,
            "max_retry_streak": turn_max_streak,
            "subagents": len(subagents),
            "markers": marker_types,
        }
        if segment_name is not None:
            turn_summary["segment"] = segment_name
        self._turns.append(turn_summary)

    def build(
        self,
        workspace: dict[str, str],
        session_start: dict[str, Any],
        checkpoints: list[dict[str, str]],
        snapshots: list[dict[str, Any]],
        cutoff_time: str | None,
        since_time: str | None = None,
        *,
        first_timestamp: str | None = None,
        last_timestamp: str | None = None,
    ) -> dict[str, Any]:
        self._flush_streak(recovered=False)
        sid = session_start.get("session_id") or workspace.get("id", "unknown")
        start_time = session_start.get("start_time") or workspace.get("created_at") or ""
        branch = session_start.get("branch") or workspace.get("branch", "unknown")
        cwd = session_start.get("cwd") or workspace.get("cwd", "unknown")
        cli_ver = session_start.get("version", "")

        in_tok = self._totals["input_tokens"]
        cache_read = self._totals["cache_read_tokens"]
        cache_hit_ratio = (
            round(cache_read / max(in_tok, cache_read), 4)
            if in_tok > 0
            else None
        )

        wall_start = first_timestamp or self._first_turn_ts or (start_time or None)
        wall_end = last_timestamp or self._last_turn_ts
        wall_ms = _duration_ms(wall_start, wall_end) if (wall_start and wall_end) else None

        max_streak = max((s["length"] for s in self._retry_streaks), default=0)
        compaction_completes = sum(1 for c in self._compactions if c.get("event") == "complete")
        compaction_count = compaction_completes if compaction_completes else len(self._compactions)

        subagents_out: list[dict[str, Any]] = []
        for rec in self._subagents.values():
            if rec["duration_ms"] is None and rec["started_at"] and rec["completed_at"]:
                rec = dict(rec)
                rec["duration_ms"] = _duration_ms(rec["started_at"], rec["completed_at"])
            subagents_out.append(rec)

        return {
            "schema": ANALYTICS_SCHEMA,
            "schema_version": ANALYTICS_SCHEMA_VERSION,
            "profile": "analysis",
            "session_id": sid,
            "start_time": start_time,
            "since": since_time,
            "cutoff": cutoff_time,
            "branch": branch,
            "cwd": cwd,
            "cli_version": cli_ver,
            "summary": {
                "turns": len(self._turns),
                "api_calls": self._totals["api_calls"],
                "models": list(self._models_order),
                "input_tokens": in_tok,
                "output_tokens": self._totals["output_tokens"],
                "cache_read_tokens": cache_read,
                "cache_write_tokens": self._totals["cache_write_tokens"],
                "reasoning_tokens": self._totals["reasoning_tokens"],
                "cache_hit_ratio": cache_hit_ratio,
                "api_ms": self._totals["api_ms"],
                "nano_aiu": self._totals["nano_aiu"],
                "wall_ms": wall_ms,
                "tool_calls": self._total_tool_calls,
                "failed_tool_calls": self._failed_tool_calls,
                "tool_duration_ms": self._tool_duration_ms,
                "retry_streak_count": len(self._retry_streaks),
                "max_retry_streak": max_streak,
                "subagent_count": len(subagents_out),
                "skill_invocations": len(self._skills),
                "instruction_updates": len(self._instruction_updates),
                "compactions": compaction_count,
                "context_clears": len(self._context_clears),
                "checkpoints": len(checkpoints),
                "rewind_snapshots": len(snapshots),
            },
            "models": dict(self._by_model),
            "segments": list(self._segments),
            "turns": list(self._turns),
            "tools": dict(self._tools),
            "failed_tools": list(self._failed_tools),
            "retry_streaks": list(self._retry_streaks),
            "subagents": subagents_out,
            "skills": sorted(self._skills, key=lambda e: e["turn"]),
            "instruction_updates": sorted(self._instruction_updates, key=lambda e: e["turn"]),
            "compactions": sorted(self._compactions, key=lambda e: e["turn"]),
            "context_clears": sorted(self._context_clears, key=lambda e: e["turn"]),
        }


def format_turn_stats(
    stats: TurnStats,
    checkpoints: list[dict[str, str]],
    snapshots: list[dict[str, Any]],
    *,
    profile: str = DEFAULT_PROFILE,
    analytics: dict[str, Any] | None = None,
) -> list[str]:
    """Render session stats from precomputed turn counts."""
    validate_profile(profile)
    parts: list[str] = []
    parts.append("## Session Stats\n")
    parts.append(f"- **Turns:** {stats.turns}")
    parts.append(f"- **Tool calls:** {stats.tool_calls}")
    if stats.failed_tool_calls:
        parts.append(f"- **Failed tool calls:** {stats.failed_tool_calls}")
    parts.append(f"- **Checkpoints:** {len(checkpoints)}")
    parts.append(f"- **Rewind snapshots:** {len(snapshots)}")
    if profile == "analysis" and analytics is not None:
        summary = analytics.get("summary", {})
        models = summary.get("models") or []
        if models:
            parts.append(f"- **Models:** {', '.join(f'`{m}`' for m in models)}")
        if summary.get("api_calls"):
            tok_parts = [
                f"in={summary['input_tokens']:,}",
                f"out={summary['output_tokens']:,}",
                f"cache_read={summary['cache_read_tokens']:,}",
            ]
            if summary.get("cache_write_tokens"):
                tok_parts.append(f"cache_write={summary['cache_write_tokens']:,}")
            if summary.get("reasoning_tokens"):
                tok_parts.append(f"reasoning={summary['reasoning_tokens']:,}")
            parts.append(f"- **API calls:** {summary['api_calls']} ({', '.join(tok_parts)})")
        if summary.get("api_ms") is not None:
            parts.append(f"- **Total API time:** {summary['api_ms']:,}ms")
        if summary.get("nano_aiu") is not None:
            parts.append(f"- **Total nano AIU:** {summary['nano_aiu']:,}")
        if summary.get("tool_duration_ms") is not None:
            parts.append(f"- **Total tool duration:** {summary['tool_duration_ms']:,}ms")
        if summary.get("retry_streak_count"):
            parts.append(
                f"- **Retry streaks:** {summary['retry_streak_count']} "
                f"(max={summary['max_retry_streak']})"
            )
        if summary.get("subagent_count"):
            parts.append(f"- **Subagents:** {summary['subagent_count']}")
        if summary.get("skill_invocations"):
            parts.append(f"- **Skills invoked:** {summary['skill_invocations']}")
        if summary.get("instruction_updates"):
            parts.append(f"- **Instruction updates:** {summary['instruction_updates']}")
        if summary.get("compactions"):
            parts.append(f"- **Compactions:** {summary['compactions']}")
        if summary.get("context_clears"):
            parts.append(f"- **Context clears:** {summary['context_clears']}")
    parts.append("")
    return parts


def _format_usage_line(usage: dict[str, Any]) -> str:
    bits: list[str] = []
    models = usage.get("models") or []
    if models:
        bits.append("model=" + ",".join(f"`{m}`" for m in models))
    bits.append(f"calls={usage['api_calls']}")
    tok = [f"in:{usage['input_tokens']:,}", f"out:{usage['output_tokens']:,}"]
    if usage.get("cache_read_tokens"):
        tok.append(f"cache_read:{usage['cache_read_tokens']:,}")
    if usage.get("cache_write_tokens"):
        tok.append(f"cache_write:{usage['cache_write_tokens']:,}")
    if usage.get("reasoning_tokens"):
        tok.append(f"reasoning:{usage['reasoning_tokens']:,}")
    bits.append("tokens=" + " ".join(tok))
    if usage.get("api_ms") is not None:
        bits.append(f"api_ms={usage['api_ms']}")
    if usage.get("nano_aiu") is not None:
        bits.append(f"nano_aiu={usage['nano_aiu']}")
    return f"*Usage: {' | '.join(bits)}*\n"


def _format_marker_line(marker: dict[str, Any]) -> str:
    mtype = marker.get("type", "")
    if mtype == "skill.invoked":
        detail: list[str] = []
        if marker.get("plugin_name"):
            detail.append(f"plugin={marker['plugin_name']}")
        if marker.get("source"):
            detail.append(f"source={marker['source']}")
        if marker.get("trigger"):
            detail.append(f"trigger={marker['trigger']}")
        suffix = f" ({', '.join(detail)})" if detail else ""
        return f"- `[skill.invoked]` `{marker.get('name', '')}`{suffix}"
    if mtype == "instruction.update":
        detail = []
        if marker.get("authority"):
            detail.append(f"authority={marker['authority']}")
        if marker.get("boundary"):
            detail.append(f"boundary={marker['boundary']}")
        if marker.get("lifetime"):
            detail.append(f"lifetime={marker['lifetime']}")
        detail.append(f"chars={marker.get('content_chars', 0)}")
        name = marker.get("name") or "unnamed"
        return f"- `[instruction.update]` `{name}` ({', '.join(detail)})"
    if mtype == "session.compaction_start":
        detail = []
        if marker.get("trigger"):
            detail.append(f"trigger={marker['trigger']}")
        if marker.get("current_tokens") is not None:
            lim = marker.get("token_limit")
            tok = f"{marker['current_tokens']:,}/{lim:,}" if lim is not None else f"{marker['current_tokens']:,}"
            detail.append(f"tokens={tok}")
        return f"- `[compaction.start]` {' '.join(detail)}".rstrip()
    if mtype == "session.compaction_complete":
        detail = []
        if marker.get("outcome"):
            detail.append(f"outcome={marker['outcome']}")
        elif marker.get("success") is not None:
            detail.append(f"success={marker['success']}")
        if marker.get("pre_tokens") is not None and marker.get("post_tokens") is not None:
            rem = marker.get("tokens_removed")
            rem_s = f" (-{rem:,})" if rem is not None else ""
            detail.append(f"tokens={marker['pre_tokens']:,}->{marker['post_tokens']:,}{rem_s}")
        if marker.get("messages_removed") is not None:
            detail.append(f"messages_removed={marker['messages_removed']}")
        if marker.get("duration_ms") is not None:
            detail.append(f"duration={marker['duration_ms']}ms")
        return f"- `[compaction.complete]` {' '.join(detail)}".rstrip()
    if mtype == "session.context_cleared":
        detail = []
        if marker.get("messages_cleared") is not None:
            detail.append(f"messages_cleared={marker['messages_cleared']}")
        if marker.get("has_initial_message"):
            detail.append("has_initial_message=true")
        return f"- `[context_cleared]` {' '.join(detail)}".rstrip()
    return f"- `[{mtype}]`"


def _format_subagent_line(entry: dict[str, Any]) -> str:
    ev = entry.get("event", "")
    name = entry.get("agent_name") or entry.get("agent_display_name") or "subagent"
    detail: list[str] = []
    if entry.get("tool_call_id"):
        detail.append(f"id=`{entry['tool_call_id']}`")
    if entry.get("parent_tool_call_id"):
        detail.append(f"parent=`{entry['parent_tool_call_id']}`")
    if entry.get("model"):
        detail.append(f"model=`{entry['model']}`")
    if ev == "started":
        if entry.get("agent_type"):
            detail.append(f"type={entry['agent_type']}")
        if entry.get("execution_mode"):
            detail.append(f"mode={entry['execution_mode']}")
    elif ev == "completed":
        if entry.get("cancelled"):
            detail.append("cancelled=true")
        if entry.get("duration_ms") is not None:
            detail.append(f"duration={entry['duration_ms']}ms")
        if entry.get("total_tokens") is not None:
            detail.append(f"tokens={entry['total_tokens']:,}")
        if entry.get("total_tool_calls") is not None:
            detail.append(f"tools={entry['total_tool_calls']}")
    elif ev == "failed":
        if entry.get("duration_ms") is not None:
            detail.append(f"duration={entry['duration_ms']}ms")
        if entry.get("error"):
            detail.append(f"error={entry['error']}")
    suffix = f" ({', '.join(detail)})" if detail else ""
    return f"- `[subagent.{ev}]` `{name}`{suffix}"


def format_turn(
    turn: dict[str, Any],
    index: int,
    *,
    profile: str = DEFAULT_PROFILE,
) -> str:
    """Render a single turn as a Markdown string."""
    validate_profile(profile)
    analysis = profile == "analysis"
    parts: list[str] = []
    parts.append(f"### Turn {index}")
    if turn.get("timestamp"):
        parts.append(f"*{fmt_ts(turn['timestamp'])}*\n")

    if analysis:
        usage = turn.get("usage")
        if usage and usage.get("api_calls"):
            parts.append(_format_usage_line(usage))

    user_msg = turn.get("user_message", "").strip()
    if user_msg:
        parts.append("**User:**\n")
        parts.append(user_msg)
        parts.append("")

    for msg in turn.get("assistant_messages", []):
        msg = msg.strip()
        if msg:
            parts.append("**Assistant:**\n")
            parts.append(msg)
            parts.append("")

    if analysis:
        markers = turn.get("markers") or []
        if markers:
            parts.append("**Markers:**\n")
            for marker in markers:
                parts.append(_format_marker_line(marker))
            parts.append("")

        subagents = turn.get("subagents") or []
        if subagents:
            parts.append("**Subagents:**\n")
            for sub in subagents:
                parts.append(_format_subagent_line(sub))
            parts.append("")

    tool_calls = turn.get("tool_calls", [])
    if tool_calls:
        parts.append("**Tool usage:**\n")
        for tc in tool_calls:
            if analysis:
                if tc.get("success") is True:
                    status = "✓"
                elif tc.get("success") is False:
                    status = "✗ FAILED"
                else:
                    status = "?"
                dur = tc.get("duration_ms")
                badge = f"{status} {dur}ms" if dur is not None else status
                extra = ""
                streak = tc.get("retry_streak")
                if streak and streak >= 2:
                    extra += f" [RETRY-STREAK x{streak}]"
                recov = tc.get("recovered_after_failures")
                if recov and recov >= 2:
                    extra += f" [RECOVERED after {recov} failures]"
                parts.append(f"- `{tc['tool']}` [{badge}]{extra} — {tc.get('args', '')}")
            else:
                status = "✓" if tc.get("success") else ("✗" if tc.get("success") is False else "?")
                parts.append(f"- `{tc['tool']}` [{status}] — {tc.get('args', '')}")
            result = tc.get("result")
            err = tc.get("error") if analysis else None
            if tc.get("success") is False and (result or err):
                body = result if result else err
                if analysis and err and result and err not in result:
                    body = f"{err}\n{result}"
                parts.append(f"  ```\n  {body}\n  ```")
            elif result and len(result) > 20:
                parts.append("  <details><summary>Result preview</summary>\n")
                parts.append(f"  ```\n  {result}\n  ```")
                parts.append("  </details>")
        parts.append("")

    return "\n".join(parts)


def _apply_stream_meta(collector: AnalysisCollector, source: Any | None) -> tuple[str | None, str | None]:
    if source is None:
        return None, None
    pre_markers = getattr(source, "pre_turn_markers", None)
    pre_subagents = getattr(source, "pre_turn_subagents", None)
    pre_usage = getattr(source, "pre_turn_usage", None)
    if pre_markers or pre_subagents or pre_usage:
        collector.add_pre_turn(pre_markers, pre_subagents, pre_usage)
    return getattr(source, "first_timestamp", None), getattr(source, "last_timestamp", None)


def format_digest(
    workspace: dict[str, str],
    session_start: dict[str, Any],
    checkpoints: list[dict[str, str]],
    turns: Iterable[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    cutoff_time: str | None,
    max_total: int,
    since_time: str | None = None,
    *,
    profile: str = DEFAULT_PROFILE,
    meta_source: Any | None = None,
) -> str:
    """Render the full digest as a single string (stdout mode).

    ``turns`` may be a lazy iterable such as a :class:`TurnStream`. Rendered
    turn text is kept only until it alone exceeds ``max_total`` (the output is
    then certain to be truncated inside the transcript); remaining turns are
    still consumed so the metadata reflects the whole window. The header is
    rendered after the last turn, so ``session_start`` is read only then.
    """
    validate_profile(profile)
    analysis = profile == "analysis"
    stats = TurnStats()
    collector = AnalysisCollector() if analysis else None
    turn_texts: list[str] = []
    turn_chars = 0
    for i, turn in enumerate(turns, 1):
        stats.add(turn)
        if collector is not None:
            collector.add_turn(turn, i)
        if max_total < 0 or turn_chars <= max_total:
            text = format_turn(turn, i, profile=profile) if analysis else format_turn(turn, i)
            turn_texts.append(text)
            turn_chars += len(text) + 1  # + the "\n" joining it to the previous part
    truncated_early = max_total >= 0 and turn_chars > max_total

    analytics_data: dict[str, Any] | None = None
    if collector is not None:
        first_ts, last_ts = _apply_stream_meta(collector, meta_source if meta_source is not None else turns)
        analytics_data = collector.build(
            workspace=workspace,
            session_start=session_start,
            checkpoints=checkpoints,
            snapshots=snapshots,
            cutoff_time=cutoff_time,
            since_time=since_time,
            first_timestamp=first_ts,
            last_timestamp=last_ts,
        )

    parts: list[str] = []
    if analysis:
        parts.extend(
            format_metadata(workspace, session_start, cutoff_time, since_time, profile=profile)
        )
    else:
        parts.extend(format_metadata(workspace, session_start, cutoff_time, since_time))
    parts.extend(format_checkpoints(checkpoints))

    parts.append("## Conversation Transcript\n")
    if checkpoints:
        parts.append("*Note: Checkpoints above cover earlier work. The transcript")
        parts.append("below includes the full session for completeness, but checkpoint")
        parts.append("content is authoritative for the periods they cover.*\n")

    parts.extend(turn_texts)

    if not truncated_early:
        if analysis:
            parts.extend(
                format_turn_stats(
                    stats, checkpoints, snapshots, profile=profile, analytics=analytics_data,
                )
            )
        else:
            parts.extend(format_turn_stats(stats, checkpoints, snapshots))

    output = "\n".join(parts)
    if len(output) > max_total:
        output = output[:max_total] + f"\n\n... [digest truncated at {max_total} chars]"
    return output


def _write_segments_core(
    workspace: dict[str, str],
    session_start: dict[str, Any],
    checkpoints: list[dict[str, str]],
    turns: Iterable[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    cutoff_time: str | None,
    output_dir: Path,
    segment_size: int,
    max_tool_output: int,
    since_time: str | None = None,
    *,
    profile: str = DEFAULT_PROFILE,
    meta_source: Any | None = None,
) -> tuple[list[str], dict[str, Any] | None]:
    validate_profile(profile)
    analysis = profile == "analysis"
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = TurnStats()
    collector = AnalysisCollector() if analysis else None
    segment_names: list[str] = []
    seg_fh: TextIO | None = None
    seg_chars = 0
    ctx_file = output_dir / DIGEST_CONTEXT_FILE
    analytics_file = output_dir / DIGEST_ANALYTICS_FILE

    try:
        # ── Turn segments ──
        for i, turn in enumerate(turns, 1):
            stats.add(turn)
            turn_text = format_turn(turn, i, profile=profile) if analysis else format_turn(turn, i)
            turn_len = len(turn_text)

            # If adding this turn would exceed the segment size, flush first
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
                collector.add_turn(turn, i, segment_name=segment_names[-1])

        if seg_fh is not None:
            seg_fh.close()
            seg_fh = None

        analytics_data: dict[str, Any] | None = None
        if collector is not None:
            first_ts, last_ts = _apply_stream_meta(
                collector, meta_source if meta_source is not None else turns,
            )
            analytics_data = collector.build(
                workspace=workspace,
                session_start=session_start,
                checkpoints=checkpoints,
                snapshots=snapshots,
                cutoff_time=cutoff_time,
                since_time=since_time,
                first_timestamp=first_ts,
                last_timestamp=last_ts,
            )
            analytics_file.write_text(
                json.dumps(analytics_data, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

        # ── Context file (the completion marker, written last) ──
        ctx_parts: list[str] = []
        if analysis:
            ctx_parts.extend(
                format_metadata(workspace, session_start, cutoff_time, since_time, profile=profile)
            )
        else:
            ctx_parts.extend(format_metadata(workspace, session_start, cutoff_time, since_time))
        ctx_parts.extend(format_checkpoints(checkpoints))
        if analysis:
            ctx_parts.extend(
                format_turn_stats(
                    stats, checkpoints, snapshots, profile=profile, analytics=analytics_data,
                )
            )
        else:
            ctx_parts.extend(format_turn_stats(stats, checkpoints, snapshots))

        # Add segment inventory so each reader knows the full picture
        total_turns = stats.turns
        ctx_parts.append("## Segment Inventory\n")
        ctx_parts.append(f"The conversation transcript ({total_turns} turns) has been split")
        ctx_parts.append("into numbered segment files in this directory. Each segment")
        ctx_parts.append("contains a consecutive batch of turns. Read them in order to")
        ctx_parts.append("reconstruct the full session.\n")
        if analysis:
            ctx_parts.append(
                f"Structured per-turn usage, tool failures/retry streaks, subagent lineage, "
                f"and lifecycle markers are also summarized in `{DIGEST_ANALYTICS_FILE}`.\n"
            )

        ctx_file.write_text("\n".join(ctx_parts), encoding="utf-8")
    except BaseException:
        # Closed segments hold whole turns and are kept. The open segment,
        # analytics sidecar, and context file (the completion marker) are
        # removed so an interrupted run never reads as a complete digest.
        unfinished = [ctx_file]
        if analysis:
            unfinished.append(analytics_file)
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

    if analysis:
        return [DIGEST_CONTEXT_FILE, DIGEST_ANALYTICS_FILE, *segment_names], analytics_data
    return [DIGEST_CONTEXT_FILE, *segment_names], None


def write_segments(
    workspace: dict[str, str],
    session_start: dict[str, Any],
    checkpoints: list[dict[str, str]],
    turns: Iterable[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    cutoff_time: str | None,
    output_dir: Path,
    segment_size: int,
    max_tool_output: int,
    since_time: str | None = None,
    *,
    profile: str = DEFAULT_PROFILE,
    meta_source: Any | None = None,
) -> list[str]:
    """Write segmented digest files to output_dir.

    Returns a list of created file paths (relative to output_dir).

    Layout:
      00-context.md     — metadata + checkpoints + stats (written last, on success)
      00-analytics.json — structured analysis sidecar (``profile="analysis"`` only)
      01-turns.md       — first batch of turns
      02-turns.md       — next batch, etc.

    Turns are never split mid-turn. Each segment file is ≤ segment_size
    chars (soft limit — a single huge turn may exceed it).

    ``turns`` may be a lazy iterable such as a :class:`TurnStream`: each turn
    is appended to its segment file as soon as it is produced, so only one
    turn is held in memory. ``00-context.md`` is written after the last turn,
    so ``session_start`` is read only then, and its presence marks a complete
    digest. If the run fails or is interrupted, segments already closed are
    kept as partial progress; the still-open segment and any ``00-context.md``
    (plus ``00-analytics.json`` in analysis mode) are removed and the original
    exception propagates.
    """
    files, _ = _write_segments_core(
        workspace=workspace,
        session_start=session_start,
        checkpoints=checkpoints,
        turns=turns,
        snapshots=snapshots,
        cutoff_time=cutoff_time,
        output_dir=output_dir,
        segment_size=segment_size,
        max_tool_output=max_tool_output,
        since_time=since_time,
        profile=profile,
        meta_source=meta_source,
    )
    return files


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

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
        if f.is_file() and (
            f.name.endswith(".md")
            or f.name in ("manifest.yaml", DIGEST_ANALYTICS_FILE)
        ):
            f.unlink()


def _create_stream(
    stream_factory: StreamFactory,
    session_dir: Path,
    cutoff: str | None,
    max_tool_output: int,
    since: str | None,
    profile: str,
) -> TurnStream:
    if profile == DEFAULT_PROFILE:
        return stream_factory(session_dir, cutoff, max_tool_output, since=since)
    return stream_factory(session_dir, cutoff, max_tool_output, since=since, profile=profile)


def build_session_digest(
    session_dir: Path,
    output_dir: Path,
    *,
    since: str | None = None,
    cutoff: str | None = None,
    segment_size: int = DEFAULT_SEGMENT_SIZE,
    max_tool_output: int = DEFAULT_MAX_TOOL_OUTPUT,
    clean: bool = True,
    on_turn: TurnObserver | None = None,
    stream_factory: StreamFactory = TurnStream,
    profile: str = DEFAULT_PROFILE,
) -> SessionDigest:
    """Collate ``session_dir`` into a segmented digest under ``output_dir``.

    Turns are streamed one at a time; ``on_turn`` sees each turn as it is
    written, so a charter can derive its own view (e.g. the ramp-up tail)
    in the same pass. ``clean`` first removes a previous run's digest files.
    ``stream_factory`` builds the turn stream (``TurnStream`` by default).
    ``profile`` selects ``"log"`` (default, compact prose) or ``"analysis"``
    (usage, tool timing/failures/retry streaks, subagent/skill/compaction
    markers, plus a compact ``00-analytics.json`` sidecar).
    Interruption semantics are those of :func:`write_segments`.
    """
    validate_profile(profile)
    if clean:
        clear_digest_dir(output_dir)
    workspace = read_workspace(session_dir)
    checkpoints = read_checkpoints(session_dir)
    snapshots = read_rewind_index(session_dir)
    stream = _create_stream(
        stream_factory, session_dir, cutoff, max_tool_output, since, profile,
    )
    stats = TurnStats()

    def _counted() -> Iterator[dict[str, Any]]:
        for turn in stream:
            stats.add(turn)
            if on_turn is not None:
                on_turn(turn)
            yield turn

    files, analytics = _write_segments_core(
        workspace=workspace,
        session_start=stream.session_start,
        checkpoints=checkpoints,
        turns=_counted(),
        snapshots=snapshots,
        cutoff_time=cutoff,
        output_dir=output_dir,
        segment_size=segment_size,
        max_tool_output=max_tool_output,
        since_time=since,
        profile=profile,
        meta_source=stream,
    )
    return SessionDigest(
        session_dir=session_dir,
        output_dir=output_dir,
        files=files,
        workspace=workspace,
        session_start=stream.session_start,
        checkpoints=checkpoints,
        snapshots=snapshots,
        stats=stats,
        turn_count=stream.turn_count,
        profile=profile,
        analytics=analytics,
    )


def render_session_digest(
    session_dir: Path,
    *,
    since: str | None = None,
    cutoff: str | None = None,
    max_tool_output: int = DEFAULT_MAX_TOOL_OUTPUT,
    max_total: int = DEFAULT_MAX_TOTAL,
    stream_factory: StreamFactory = TurnStream,
    profile: str = DEFAULT_PROFILE,
) -> str:
    """Render ``session_dir`` as one digest string, bounded by ``max_total``."""
    validate_profile(profile)
    stream = _create_stream(
        stream_factory, session_dir, cutoff, max_tool_output, since, profile,
    )
    return format_digest(
        workspace=read_workspace(session_dir),
        session_start=stream.session_start,
        checkpoints=read_checkpoints(session_dir),
        turns=stream,
        snapshots=read_rewind_index(session_dir),
        cutoff_time=cutoff,
        max_total=max_total,
        since_time=since,
        profile=profile,
        meta_source=stream,
    )
