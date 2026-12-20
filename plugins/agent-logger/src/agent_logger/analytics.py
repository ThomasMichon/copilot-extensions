"""Programmatic per-session token, cost, guidance, tool, and subagent analytics.

Streams a Copilot CLI session (live directory or compressed archive via
:mod:`agent_logger.sessions`) one JSONL event at a time so multi-tens-of-MB
transcripts are analyzed with bounded memory. Produces a content-free,
schema-versioned JSON document (``agent-logger.session-analytics``, v1) that
feeds daily machine/fleet dataset compilation without exposing raw prompts or
secrets.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from agent_logger import sessions
from agent_logger.journal_chain import HEAD_SEGMENT, iter_history_lines, live_segment_opener
from agent_logger.secret_patterns import redact

SESSION_ANALYTICS_SCHEMA = "agent-logger.session-analytics"
SESSION_ANALYTICS_VERSION = 1
RATE_CARD_SCHEMA = "agent-logger.rate-card"
RATE_CARD_VERSION = 1

# Cap individual turn active duration when a session was left open/idle
# between turn_start and turn_end (e.g., laptop sleep or waiting on user).
_MAX_SINGLE_TURN_MS = 30 * 60 * 1000  # 30 minutes

# Guidance-file classification patterns (matched on normalized POSIX paths).
_GUIDANCE_BASENAMES = frozenset({
    "agents.md",
    "claude.md",
    "copilot-instructions.md",
    "contributing.md",
    "review.md",
    "skill.md",
    "testing.md",
})
_GUIDANCE_SUFFIXES = (".mdc", ".instructions.md")
_GUIDANCE_DIR_SEGMENTS = frozenset({
    "references",
    "docs",
    "visions",
    "rules",
    "skills",
    ".ai",
    ".github",
})
_READ_TOOL_NAMES = frozenset({
    "view",
    "read",
    "read_file",
    "get_file",
    "view_file",
})
_WORKTREE_RE = re.compile(r"\.worktrees[/\\]([^/\\]+)", re.IGNORECASE)
_WORKTREE_BRANCH_RE = re.compile(r"^worktree/(.+)$")
_RETRY_STREAK_MIN = 3
_TRACKED_EVENT_TYPES = frozenset({
    "session.start",
    "session.title_changed",
    "session.mode_changed",
    "session.task_complete",
    "session.tool_baseline",
    "user.message",
    "assistant.turn_start",
    "assistant.turn_end",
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
    "session.shutdown",
})
# Order-independent fast pre-filter: a line is skipped only when none of the
# tracked event type strings appear anywhere in the raw JSONL line.
_TRACKED_EVENT_FAST_RE = re.compile(
    '"(?:' + "|".join(re.escape(t) for t in sorted(_TRACKED_EVENT_TYPES)) + ')"'
)


# ---------------------------------------------------------------------------
# Rate cards (injectable, never hardcoded)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelRate:
    """Per-million-token rates for one model (currency defined by RateCard)."""

    input_per_1m: float
    output_per_1m: float
    cache_read_per_1m: float = 0.0
    cache_write_per_1m: float = 0.0
    reasoning_per_1m: float | None = None
    reasoning_included_in_output: bool = True


@dataclass(frozen=True)
class RateCard:
    """Injectable model-to-currency rate card."""

    currency: str = "USD"
    models: dict[str, ModelRate] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    nano_aiu_usd_per_aiu: float | None = None
    source_label: str | None = None

    def resolve_model(self, model: str) -> ModelRate | None:
        if not model:
            return None
        key = model.strip()
        if key in self.models:
            return self.models[key]
        low = key.lower()
        if low in self.models:
            return self.models[low]
        target = self.aliases.get(key) or self.aliases.get(low)
        if target:
            return self.models.get(target) or self.models.get(target.lower())
        return None


def _finite_nonneg(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"rate card field {name!r} must be a non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"rate card field {name!r} must be finite and >= 0")
    return result


def load_rate_card(path: Path) -> RateCard:
    """Load a JSON or YAML rate-card file."""
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        data = yaml.safe_load(raw_text)
    else:
        data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"rate card must be a JSON/YAML object: {path}")
    schema = data.get("schema")
    if schema is not None and schema != RATE_CARD_SCHEMA:
        raise ValueError(f"unsupported rate card schema: {schema!r}")
    version = data.get("version", RATE_CARD_VERSION)
    if version != RATE_CARD_VERSION:
        raise ValueError(f"unsupported rate card version: {version!r}")

    currency = str(data.get("currency") or "USD").strip().upper()
    raw_models = data.get("models") or {}
    if not isinstance(raw_models, dict):
        raise ValueError("rate card 'models' must be a mapping")
    models: dict[str, ModelRate] = {}
    for model_id, entry in raw_models.items():
        if not isinstance(entry, dict):
            raise ValueError(f"rate card entry for {model_id!r} must be a mapping")
        inp = _finite_nonneg(entry.get("input_per_1m"), f"{model_id}.input_per_1m")
        out = _finite_nonneg(entry.get("output_per_1m"), f"{model_id}.output_per_1m")
        cr = (
            _finite_nonneg(entry["cache_read_per_1m"], f"{model_id}.cache_read_per_1m")
            if entry.get("cache_read_per_1m") is not None
            else 0.0
        )
        cw = (
            _finite_nonneg(entry["cache_write_per_1m"], f"{model_id}.cache_write_per_1m")
            if entry.get("cache_write_per_1m") is not None
            else 0.0
        )
        rp = (
            _finite_nonneg(entry["reasoning_per_1m"], f"{model_id}.reasoning_per_1m")
            if entry.get("reasoning_per_1m") is not None
            else None
        )
        inc = bool(entry.get("reasoning_included_in_output", True))
        models[str(model_id).strip()] = ModelRate(
            input_per_1m=inp,
            output_per_1m=out,
            cache_read_per_1m=cr,
            cache_write_per_1m=cw,
            reasoning_per_1m=rp,
            reasoning_included_in_output=inc,
        )

    raw_aliases = data.get("aliases") or {}
    if not isinstance(raw_aliases, dict):
        raise ValueError("rate card 'aliases' must be a mapping")
    aliases = {str(k).strip(): str(v).strip() for k, v in raw_aliases.items()}

    aiu_rate: float | None = None
    if data.get("nano_aiu_usd_per_aiu") is not None:
        aiu_rate = _finite_nonneg(data["nano_aiu_usd_per_aiu"], "nano_aiu_usd_per_aiu")

    return RateCard(
        currency=currency,
        models=models,
        aliases=aliases,
        nano_aiu_usd_per_aiu=aiu_rate,
        source_label=path.name,
    )


def price_usage_bucket(
    model: str,
    *,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    total_nano_aiu: int,
    rate_card: RateCard | None,
) -> tuple[float | None, str]:
    """Compute monetary cost for one model bucket.

    Returns ``(cost, cost_source)`` where ``cost`` is ``None`` (never ``0``)
    when the model cannot be priced from *rate_card*.
    """
    if rate_card is None:
        return None, "unpriced"
    rate = rate_card.resolve_model(model)
    if rate is not None:
        cost = (
            (uncached_input_tokens / 1_000_000.0) * rate.input_per_1m
            + (cache_read_tokens / 1_000_000.0) * rate.cache_read_per_1m
            + (cache_write_tokens / 1_000_000.0) * rate.cache_write_per_1m
            + (output_tokens / 1_000_000.0) * rate.output_per_1m
        )
        if not rate.reasoning_included_in_output and rate.reasoning_per_1m is not None:
            cost += (reasoning_tokens / 1_000_000.0) * rate.reasoning_per_1m
        return round(cost, 6), "rate-card-tokens"
    if rate_card.nano_aiu_usd_per_aiu is not None and total_nano_aiu > 0:
        aiu = total_nano_aiu / 1_000_000_000.0
        return round(aiu * rate_card.nano_aiu_usd_per_aiu, 6), "rate-card-aiu"
    return None, "unpriced"


# ---------------------------------------------------------------------------
# Timestamp, timezone, and path helpers
# ---------------------------------------------------------------------------


def resolve_timezone(tz_name: str | None) -> timezone | ZoneInfo:
    """Resolve an IANA timezone name, defaulting to UTC."""
    if not tz_name or tz_name.strip().upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(tz_name.strip())
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(f"invalid timezone: {tz_name!r}") from exc


def parse_iso_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _day_for_dt(dt: datetime | None, tz: timezone | ZoneInfo) -> str:
    if dt is None:
        return "unknown"
    return dt.astimezone(tz).strftime("%Y-%m-%d")


def _extract_worktree_id(cwd: str | None, git_root: str | None, branch: str | None) -> str | None:
    for candidate in (cwd, git_root):
        if candidate:
            match = _WORKTREE_RE.search(candidate)
            if match:
                return match.group(1)
    if branch:
        match = _WORKTREE_BRANCH_RE.match(branch.strip())
        if match:
            return match.group(1)
    return None


def _extract_repo_name(
    repository: str | None,
    origin: dict[str, Any],
    git_root: str | None,
    cwd: str | None,
) -> str | None:
    if repository and isinstance(repository, str) and repository.strip():
        return repository.strip()
    origin_repo = origin.get("source_repo") or origin.get("repo")
    if isinstance(origin_repo, str) and origin_repo.strip():
        return origin_repo.strip()
    for candidate in (git_root, cwd):
        if not candidate:
            continue
        norm = candidate.replace("\\", "/").rstrip("/")
        wt = re.search(r"/([^/]+)\.worktrees(?:/|$)", norm, re.IGNORECASE)
        if wt:
            return wt.group(1)
        leaf = norm.rsplit("/", 1)[-1]
        if leaf and not leaf.endswith(":"):
            return leaf
    return None


def classify_guidance_path(raw_path: str) -> str | None:
    """Return a sanitized, repo-relative guidance key if *raw_path* is guidance.

    Returns ``None`` for non-guidance source/data files. Strips machine-local
    absolute prefixes (home dirs, drive letters, worktree roots) so counts
    aggregate cleanly across machines without leaking operator paths.
    """
    if not raw_path or not isinstance(raw_path, str):
        return None
    norm = raw_path.strip().replace("\\", "/")
    if not norm:
        return None
    lower = norm.lower()
    basename = lower.rsplit("/", 1)[-1]
    parts = [p for p in norm.split("/") if p]
    lower_parts = [p.lower() for p in parts]

    is_guidance = (
        basename in _GUIDANCE_BASENAMES
        or basename.endswith(_GUIDANCE_SUFFIXES)
        or (
            basename.endswith(".md")
            and any(seg in _GUIDANCE_DIR_SEGMENTS for seg in lower_parts[:-1])
        )
    )
    if not is_guidance:
        return None

    # Anchor at well-known plugin/repo markers to produce a portable relative key.
    for anchor in (
        "installed-plugins",
        ".ai",
        ".github",
        "plugins",
        "skills",
        "docs",
        "visions",
        "references",
        "rules",
        "instructions",
    ):
        if anchor in lower_parts:
            idx = lower_parts.index(anchor)
            if anchor == "installed-plugins" and idx + 2 < len(parts):
                return "/".join(parts[idx + 2 :])
            return "/".join(parts[idx:])

    # Worktree / repo checkout root fallback: keep everything after the worktree id.
    for idx, seg in enumerate(lower_parts):
        if seg.endswith(".worktrees") and idx + 2 < len(parts):
            return "/".join(parts[idx + 2 :])

    # Generic fallback: last 3 path segments max (never emits drive or user home).
    tail = [p for p in parts[-3:] if not p.endswith(":")]
    return "/".join(tail) if tail else basename


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def _safe_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return max(0.0, float(value))
    return 0.0


def _error_signature(text: str) -> str:
    """Reduce a tool error string to a short, redacted category signature."""
    cleaned = redact(text).strip()
    if not cleaned:
        return "empty-error"
    first_line = cleaned.splitlines()[0].strip()
    first_line = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", first_line, flags=re.IGNORECASE)
    first_line = re.sub(r"\b\d{4,}\b", "<n>", first_line)
    if len(first_line) > 120:
        first_line = first_line[:117] + "..."
    return first_line


def _args_fingerprint(tool_name: str, args: Any) -> str:
    try:
        serialized = json.dumps(args, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    except (TypeError, ValueError):
        serialized = str(args)
    digest = hashlib.sha256(f"{tool_name}:{serialized}".encode()).hexdigest()[:12]
    return f"{tool_name}:{digest}"


# ---------------------------------------------------------------------------
# Mutable accumulator for a model / day usage bucket
# ---------------------------------------------------------------------------


@dataclass
class _UsageBucket:
    calls: int = 0
    subagent_calls: int = 0
    uncached_input_tokens: int = 0
    input_tokens_total: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_nano_aiu: int = 0
    request_multiplier: float = 0.0
    api_duration_ms: float = 0.0
    ttft_ms_sum: float = 0.0
    ttft_count: int = 0

    def add(
        self,
        *,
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
        self.calls += calls
        if is_subagent:
            self.subagent_calls += calls
        self.uncached_input_tokens += uncached_input
        self.input_tokens_total += input_total
        self.cache_read_tokens += cache_read
        self.cache_write_tokens += cache_write
        self.output_tokens += output
        self.reasoning_tokens += reasoning
        self.total_nano_aiu += nano_aiu
        self.request_multiplier += multiplier
        self.api_duration_ms += duration_ms
        if ttft_ms is not None and ttft_ms > 0:
            self.ttft_ms_sum += ttft_ms
            self.ttft_count += 1

    def to_dict(
        self,
        model: str | None = None,
        *,
        rate_card: RateCard | None = None,
        active_duration_ms: float | None = None,
    ) -> dict[str, Any]:
        total_tokens = (
            self.uncached_input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )
        prompt_tokens = (
            self.uncached_input_tokens + self.cache_read_tokens + self.cache_write_tokens
        )
        cache_hit_ratio = (
            round(self.cache_read_tokens / prompt_tokens, 4) if prompt_tokens > 0 else None
        )
        api_minutes = self.api_duration_ms / 60_000.0 if self.api_duration_ms > 0 else 0.0
        eff_ms = (
            active_duration_ms
            if active_duration_ms is not None and active_duration_ms > 0
            else self.api_duration_ms
        )
        eff_minutes = eff_ms / 60_000.0 if eff_ms > 0 else 0.0

        cost_usd: float | None = None
        cost_source = "unpriced"
        if model is not None:
            cost_usd, cost_source = price_usage_bucket(
                model,
                uncached_input_tokens=self.uncached_input_tokens,
                cache_read_tokens=self.cache_read_tokens,
                cache_write_tokens=self.cache_write_tokens,
                output_tokens=self.output_tokens,
                reasoning_tokens=self.reasoning_tokens,
                total_nano_aiu=self.total_nano_aiu,
                rate_card=rate_card,
            )

        out: dict[str, Any] = {
            "calls": self.calls,
            "subagent_calls": self.subagent_calls,
            "uncached_input_tokens": self.uncached_input_tokens,
            "input_tokens_total": self.input_tokens_total,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": total_tokens,
            "total_nano_aiu": self.total_nano_aiu,
            "total_aiu": round(self.total_nano_aiu / 1_000_000_000.0, 6),
            "request_multiplier": round(self.request_multiplier, 4),
            "api_duration_ms": round(self.api_duration_ms, 2),
            "avg_ttft_ms": (
                round(self.ttft_ms_sum / self.ttft_count, 2) if self.ttft_count else None
            ),
            "cache_hit_ratio": cache_hit_ratio,
            "tokens_per_api_minute": (
                round(total_tokens / api_minutes, 2) if api_minutes > 0 else None
            ),
            "output_tokens_per_api_minute": (
                round(self.output_tokens / api_minutes, 2) if api_minutes > 0 else None
            ),
            "aiu_per_api_minute": (
                round((self.total_nano_aiu / 1_000_000_000.0) / api_minutes, 6)
                if api_minutes > 0 and self.total_nano_aiu > 0
                else None
            ),
            "cost_usd": cost_usd,
            "cost_source": cost_source,
            "usd_per_api_minute": (
                round(cost_usd / api_minutes, 6)
                if cost_usd is not None and api_minutes > 0
                else None
            ),
            "usd_per_active_minute": (
                round(cost_usd / eff_minutes, 6)
                if cost_usd is not None and eff_minutes > 0
                else None
            ),
        }
        return out


# ---------------------------------------------------------------------------
# Token extraction helpers
# ---------------------------------------------------------------------------


def _extract_token_split(usage: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Return ``(uncached_input, input_total, cache_read, cache_write, output, reasoning)``.

    Copilot CLI's ``inputTokens`` is typically inclusive of ``cacheReadTokens``
    and ``cacheWriteTokens``, while ``copilotUsage.tokenDetails`` explicitly
    breaks out non-cached ``input`` tokens. Prefer ``tokenDetails`` when
    present so cached tokens are never double-billed as uncached input.
    """
    input_total = _safe_int(usage.get("inputTokens"))
    cache_read = _safe_int(usage.get("cacheReadTokens"))
    cache_write = _safe_int(usage.get("cacheWriteTokens"))
    output = _safe_int(usage.get("outputTokens"))
    reasoning = _safe_int(usage.get("reasoningTokens"))

    uncached_from_details: int | None = None
    copilot_usage = usage.get("copilotUsage")
    if isinstance(copilot_usage, dict):
        details = copilot_usage.get("tokenDetails")
        if isinstance(details, list):
            detail_totals: dict[str, int] = defaultdict(int)
            for item in details:
                if isinstance(item, dict) and isinstance(item.get("tokenType"), str):
                    detail_totals[item["tokenType"]] += _safe_int(item.get("tokenCount"))
            if "input" in detail_totals:
                uncached_from_details = detail_totals["input"]
            if cache_read == 0 and "cache_read" in detail_totals:
                cache_read = detail_totals["cache_read"]
            if cache_write == 0 and "cache_write" in detail_totals:
                cache_write = detail_totals["cache_write"]
            if output == 0 and "output" in detail_totals:
                output = detail_totals["output"]

    if uncached_from_details is not None:
        uncached_input = uncached_from_details
        if input_total < uncached_input + cache_read + cache_write:
            input_total = uncached_input + cache_read + cache_write
    elif input_total >= cache_read + cache_write:
        uncached_input = input_total - cache_read - cache_write
    else:
        # Provider emitted non-inclusive inputTokens alongside cache counts.
        uncached_input = input_total
        input_total = uncached_input + cache_read + cache_write

    return uncached_input, input_total, cache_read, cache_write, output, reasoning


def _extract_nano_aiu(usage: dict[str, Any]) -> int:
    copilot_usage = usage.get("copilotUsage")
    if isinstance(copilot_usage, dict) and copilot_usage.get("totalNanoAiu") is not None:
        return _safe_int(copilot_usage.get("totalNanoAiu"))
    if usage.get("totalNanoAiu") is not None:
        return _safe_int(usage.get("totalNanoAiu"))
    return 0


def _read_usage_evidence_fallback(ref: sessions.SessionRef) -> list[dict[str, Any]]:
    """Read source-qualified records from ``usage-evidence.json`` when present.

    Prefer ``session-store`` if present, otherwise ``transcript``; never sum
    competing sources.
    """
    raw = sessions.read_member(ref, "usage-evidence.json")
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return []
    records = payload.get("records")
    if not isinstance(records, list):
        return []
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("source"), str):
            by_source[rec["source"]].append(rec)
    if by_source.get("session-store"):
        return by_source["session-store"]
    return by_source.get("transcript", [])


# ---------------------------------------------------------------------------
# Main session analyzer
# ---------------------------------------------------------------------------


def _path_to_ref(session_path: Path) -> sessions.SessionRef:
    resolved = session_path.expanduser().resolve()
    if resolved.is_dir():
        return sessions.SessionRef(id=resolved.name, kind="live", path=resolved)
    stem = sessions.archive_stem(resolved)
    if resolved.is_file() and stem is not None:
        return sessions.SessionRef(
            id=stem, kind="archive", path=resolved, store=resolved.parent
        )
    raise FileNotFoundError(f"not a live session directory or archive: {session_path}")


def _iter_events_lines(
    ref: sessions.SessionRef, *, since_cutoff_epoch: float | None = None
) -> Iterator[str]:
    """Stream event lines; when ``since_cutoff_epoch`` is set on a live rotated
    session, stop walking immutable predecessor segments older than the cutoff.
    """
    if ref.kind == "live" and since_cutoff_epoch is not None:
        base_opener = live_segment_opener(ref.path)

        @contextmanager
        def _bounded_opener(name: str) -> Iterator[Iterable[str] | None]:
            if name != HEAD_SEGMENT:
                seg_path = ref.path / name
                try:
                    if seg_path.stat().st_mtime < since_cutoff_epoch:
                        yield None
                        return
                except OSError:
                    yield None
                    return
            with base_opener(name) as lines:
                yield lines

        yield from iter_history_lines(_bounded_opener)
        return

    with sessions.open_events_stream(ref) as stream:
        if stream is not None:
            yield from stream


def analyze_session(
    session: Path | sessions.SessionRef,
    *,
    machine: str | None = None,
    rate_card: RateCard | None = None,
    tz_name: str | None = None,
    since_cutoff_epoch: float | None = None,
) -> dict[str, Any]:
    """Stream one session and return its structured analytics document."""
    ref = session if isinstance(session, sessions.SessionRef) else _path_to_ref(session)
    tz = resolve_timezone(tz_name)
    workspace = sessions.read_workspace(ref)
    origin = sessions.read_origin(ref)

    session_id = ref.id
    effective_machine = (
        machine or origin.get("machine") or origin.get("host") or "unknown"
    )
    cwd = workspace.get("cwd") or ""
    git_root = workspace.get("git_root") or ""
    branch = workspace.get("branch") or ""
    repository = workspace.get("repository") or ""
    summary = workspace.get("summary") or ""
    copilot_version = ""
    selected_model = ""
    reasoning_effort = ""
    context_tier = ""

    first_ts: datetime | None = parse_iso_timestamp(workspace.get("created_at"))
    last_ts: datetime | None = parse_iso_timestamp(workspace.get("updated_at"))

    # Usage accounting
    seen_usage_ids: set[str] = set()
    model_buckets: dict[str, _UsageBucket] = defaultdict(_UsageBucket)
    # day -> model -> _UsageBucket
    day_model_buckets: dict[str, dict[str, _UsageBucket]] = defaultdict(
        lambda: defaultdict(_UsageBucket)
    )
    day_turn_counts: Counter[str] = Counter()
    day_tool_counts: Counter[str] = Counter()
    day_tool_failures: Counter[str] = Counter()
    day_active_ms: defaultdict[str, float] = defaultdict(float)
    accounting_source = "none"

    # Fallback snapshot from session.shutdown if no per-call records exist
    shutdown_snapshot: dict[str, Any] | None = None
    shutdown_ts: datetime | None = None

    # Guidance footprint & ingestion
    tool_token_counts: list[int] = []
    available_tool_counts: list[int] = []
    system_token_snapshots: list[int] = []
    tool_def_token_snapshots: list[int] = []
    first_turn_input_tokens: int | None = None
    tool_baseline_count: int | None = None

    instruction_updates: dict[str, dict[str, Any]] = {}
    skills_invoked: dict[str, dict[str, Any]] = {}
    guidance_files_read: dict[str, dict[str, Any]] = {}

    # Turn timing & counts
    user_message_count = 0
    turn_start_count = 0
    turn_end_count = 0
    open_turns: dict[str, datetime] = {}
    active_turn_duration_ms = 0.0
    last_event_type = ""

    # Tool reliability & retry streaks
    pending_tools: dict[str, tuple[str, datetime | None, str | None, str]] = {}
    tool_stats: dict[str, dict[str, Any]] = {}
    last_tool_fp = ""
    current_tool_fp_streak = 0
    max_identical_tool_retry_streak = 0
    retry_streak_tools: Counter[str] = Counter()

    # Subagents
    pending_subagents: dict[str, dict[str, Any]] = {}
    subagent_by_type: dict[str, dict[str, Any]] = {}
    subagents_started = 0
    subagents_completed = 0
    subagent_total_tokens = 0
    subagent_total_tool_calls = 0
    subagent_total_duration_ms = 0.0

    # Context pressure & autopilot/stuck signals
    compactions = 0
    compaction_tokens_removed = 0
    context_rollovers = 0
    task_complete_count = 0
    entered_autopilot = False
    event_count = 0

    def _record_usage(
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
        nonlocal first_turn_input_tokens
        m = model or "unknown"
        day = _day_for_dt(ts or first_ts, tz)
        if first_turn_input_tokens is None and not is_subagent and input_total > 0:
            first_turn_input_tokens = input_total
        model_buckets[m].add(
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
        day_model_buckets[day][m].add(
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
                "durations_ms": [],
                "result_tokens": 0,
                "current_fail_streak": 0,
                "max_consecutive_failures": 0,
                "errors": Counter(),
            }
            tool_stats[name] = entry
        return entry

    for raw_line in _iter_events_lines(ref, since_cutoff_epoch=since_cutoff_epoch):
        line = raw_line.strip()
        if not line:
            continue
        head = line[:300]
        if '"type"' in head:
            if _TRACKED_EVENT_FAST_RE.search(head) is None:
                event_count += 1
                continue
        elif _TRACKED_EVENT_FAST_RE.search(line) is None:
            event_count += 1
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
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
        day = _day_for_dt(ts or first_ts, tz)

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
            if isinstance(title, str) and title.strip() and not summary:
                summary = title.strip()

        elif etype == "session.mode_changed":
            new_mode = str(data.get("newMode") or "").lower()
            if "autopilot" in new_mode:
                entered_autopilot = True

        elif etype == "session.task_complete":
            task_complete_count += 1

        elif etype == "session.tool_baseline":
            tools_list = data.get("tools")
            if isinstance(tools_list, list):
                tool_baseline_count = len(tools_list)

        elif etype == "user.message":
            user_message_count += 1

        elif etype == "assistant.turn_start":
            if not data.get("parentToolCallId"):
                turn_start_count += 1
                day_turn_counts[day] += 1
                mode = str(data.get("agentMode") or "").lower()
                if "autopilot" in mode:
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
                    delta_ms = max(0.0, (ts - started).total_seconds() * 1000.0)
                    bounded = min(delta_ms, float(_MAX_SINGLE_TURN_MS))
                    active_turn_duration_ms += bounded
                    day_active_ms[day] += bounded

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
                if uid in seen_usage_ids:
                    continue
                seen_usage_ids.add(uid)
            accounting_source = "transcript-usage-record"
            u_in, in_tot, cr, cw, out_t, reas = _extract_token_split(usage)
            nano_aiu = _extract_nano_aiu(usage)
            model = str(usage.get("model") or selected_model or "unknown")
            ttft = usage.get("timeToFirstTokenMs")
            is_sub = bool(usage.get("parentToolCallId") or usage.get("agentId"))
            _record_usage(
                ts=ts,
                model=model,
                uncached_input=u_in,
                input_total=in_tot,
                cache_read=cr,
                cache_write=cw,
                output=out_t,
                reasoning=reas,
                nano_aiu=nano_aiu,
                multiplier=_safe_float(usage.get("cost")),
                duration_ms=_safe_float(usage.get("duration")),
                ttft_ms=_safe_float(ttft) if ttft is not None else None,
                is_subagent=is_sub,
            )
            if not is_sub:
                ttc = usage.get("toolTokenCount")
                if isinstance(ttc, int) and ttc >= 0:
                    tool_token_counts.append(ttc)
                atc = usage.get("availableToolCount")
                if isinstance(atc, int) and atc >= 0:
                    available_tool_counts.append(atc)

        elif etype == "assistant.usage":
            if accounting_source == "transcript-usage-record":
                continue
            ev_id = event.get("id")
            if isinstance(ev_id, str) and ev_id:
                if ev_id in seen_usage_ids:
                    continue
                seen_usage_ids.add(ev_id)
            accounting_source = "transcript-assistant-usage"
            u_in, in_tot, cr, cw, out_t, reas = _extract_token_split(data)
            nano_aiu = _extract_nano_aiu(data)
            model = str(data.get("model") or selected_model or "unknown")
            is_sub = bool(data.get("parentToolCallId") or data.get("agentId"))
            _record_usage(
                ts=ts,
                model=model,
                uncached_input=u_in,
                input_total=in_tot,
                cache_read=cr,
                cache_write=cw,
                output=out_t,
                reasoning=reas,
                nano_aiu=nano_aiu,
                multiplier=_safe_float(data.get("cost")),
                duration_ms=_safe_float(data.get("duration")),
                is_subagent=is_sub,
            )

        elif etype == "session.compaction_complete":
            if data.get("success") is not False:
                compactions += 1
                compaction_tokens_removed += _safe_int(data.get("tokensRemoved"))
            sys_tok = data.get("systemTokens")
            if isinstance(sys_tok, int) and sys_tok > 0:
                system_token_snapshots.append(sys_tok)
            tdef_tok = data.get("toolDefinitionsTokens")
            if isinstance(tdef_tok, int) and tdef_tok > 0:
                tool_def_token_snapshots.append(tdef_tok)

        elif etype == "session.context_cleared":
            context_rollovers += 1

        elif etype == "instruction.update":
            name = str(data.get("name") or "unnamed")
            content = data.get("content")
            chars = len(content) if isinstance(content, str) else 0
            entry = instruction_updates.setdefault(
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
            sname = str(data.get("name") or data.get("skillName") or "unnamed")
            plugin = str(data.get("pluginName") or "")
            key = f"{plugin}:{sname}" if plugin else sname
            content = data.get("content")
            chars = len(content) if isinstance(content, str) else _safe_int(
                data.get("contentLength") or data.get("bytes")
            )
            entry = skills_invoked.setdefault(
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
            gpath: str | None = None
            if tname in _READ_TOOL_NAMES and isinstance(targs, dict):
                raw_p = targs.get("path") or targs.get("file_path") or targs.get("file")
                if isinstance(raw_p, str):
                    gpath = classify_guidance_path(raw_p)
            fp = _args_fingerprint(tname, targs)
            if fp == last_tool_fp:
                current_tool_fp_streak += 1
            else:
                last_tool_fp = fp
                current_tool_fp_streak = 1
            if current_tool_fp_streak > max_identical_tool_retry_streak:
                max_identical_tool_retry_streak = current_tool_fp_streak
            if current_tool_fp_streak == _RETRY_STREAK_MIN:
                retry_streak_tools[tname] += 1
            if call_id:
                pending_tools[call_id] = (tname, ts, gpath, day)

        elif etype == "tool.execution_complete":
            call_id = str(data.get("toolCallId") or "")
            started_info = pending_tools.pop(call_id, None)
            tname = started_info[0] if started_info else str(
                data.get("toolName") or "unknown"
            )
            started_ts = started_info[1] if started_info else None
            gpath = started_info[2] if started_info else None
            tool_day = started_info[3] if started_info else day
            success = data.get("success", True) is not False

            entry = _ensure_tool_entry(tname)
            entry["calls"] += 1
            day_tool_counts[tool_day] += 1
            if started_ts is not None and ts is not None:
                dur_ms = max(0.0, (ts - started_ts).total_seconds() * 1000.0)
                entry["durations_ms"].append(dur_ms)

            # Extract token count from toolTelemetry or estimate from content length
            telemetry = data.get("toolTelemetry")
            metrics = telemetry.get("metrics") if isinstance(telemetry, dict) else None
            rtok = (
                _safe_int(metrics.get("result_token_count"))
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

            if not success:
                entry["failures"] += 1
                day_tool_failures[tool_day] += 1
                entry["current_fail_streak"] += 1
                if entry["current_fail_streak"] > entry["max_consecutive_failures"]:
                    entry["max_consecutive_failures"] = entry["current_fail_streak"]
                err_obj = data.get("error")
                err_msg = (
                    err_obj.get("message")
                    if isinstance(err_obj, dict) and err_obj.get("message")
                    else (str(err_obj) if err_obj else str(result_text))
                )
                entry["errors"][_error_signature(str(err_msg))] += 1
            else:
                entry["current_fail_streak"] = 0

            if gpath is not None and success:
                g_entry = guidance_files_read.setdefault(
                    gpath,
                    {"path": gpath, "reads": 0, "est_tokens": 0},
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
            atype = (
                info["agent_type"]
                if info
                else str(data.get("agentName") or "unknown")
            )
            stoks = _safe_int(data.get("totalTokens"))
            stools = _safe_int(data.get("totalToolCalls"))
            sdur = _safe_float(data.get("durationMs"))
            subagent_total_tokens += stoks
            subagent_total_tool_calls += stools
            subagent_total_duration_ms += sdur
            bucket = subagent_by_type.setdefault(
                atype,
                {
                    "agent_type": atype,
                    "started": 0,
                    "completed": 0,
                    "total_tokens": 0,
                    "total_tool_calls": 0,
                    "total_duration_ms": 0.0,
                },
            )
            bucket["completed"] += 1
            bucket["total_tokens"] += stoks
            bucket["total_tool_calls"] += stools
            bucket["total_duration_ms"] += sdur

        elif etype == "session.shutdown":
            snap = data.get("accountingSnapshot")
            if isinstance(snap, dict):
                shutdown_snapshot = snap
                shutdown_ts = ts

    # Fallback 1: usage-evidence.json sidecar when transcript had no per-call usage
    if not model_buckets:
        ev_records = _read_usage_evidence_fallback(ref)
        if ev_records:
            accounting_source = "usage-evidence"
            for rec in ev_records:
                vals = rec.get("values")
                if not isinstance(vals, dict):
                    continue
                mult = _safe_int(rec.get("multiplicity") or 1) or 1
                in_tot = _safe_int(vals.get("input_tokens")) * mult
                cr = _safe_int(vals.get("cache_read_tokens")) * mult
                cw = _safe_int(vals.get("cache_write_tokens")) * mult
                out_t = _safe_int(vals.get("output_tokens")) * mult
                reas = _safe_int(vals.get("reasoning_tokens")) * mult
                u_in = (in_tot - cr - cw) if in_tot >= cr + cw else in_tot
                if in_tot < u_in + cr + cw:
                    in_tot = u_in + cr + cw
                _record_usage(
                    ts=parse_iso_timestamp(vals.get("created_at")),
                    model=str(vals.get("model") or selected_model or "unknown"),
                    uncached_input=u_in,
                    input_total=in_tot,
                    cache_read=cr,
                    cache_write=cw,
                    output=out_t,
                    reasoning=reas,
                    nano_aiu=_safe_int(vals.get("total_nano_aiu")) * mult,
                    multiplier=_safe_float(vals.get("request_multiplier")) * mult,
                    duration_ms=_safe_float(vals.get("duration_ms")) * mult,
                    is_subagent=bool(
                        vals.get("parent_tool_call_id") or vals.get("agent_id")
                    ),
                    calls=mult,
                )

    # Fallback 2: session.shutdown accountingSnapshot.modelMetrics
    if not model_buckets and shutdown_snapshot is not None:
        mmetrics = shutdown_snapshot.get("modelMetrics")
        if isinstance(mmetrics, dict) and mmetrics:
            accounting_source = "shutdown-snapshot"
            snap_dur_ms = _safe_float(shutdown_snapshot.get("totalApiDurationMs"))
            total_reqs = sum(
                _safe_int(m.get("requests", {}).get("count"))
                for m in mmetrics.values()
                if isinstance(m, dict)
            )
            for model_name, metrics_entry in mmetrics.items():
                if not isinstance(metrics_entry, dict):
                    continue
                usage_part = metrics_entry.get("usage") or {}
                reqs_part = metrics_entry.get("requests") or {}
                req_count = _safe_int(reqs_part.get("count"))
                in_tot = _safe_int(usage_part.get("inputTokens"))
                cr = _safe_int(usage_part.get("cacheReadTokens"))
                cw = _safe_int(usage_part.get("cacheWriteTokens"))
                out_t = _safe_int(usage_part.get("outputTokens"))
                reas = _safe_int(usage_part.get("reasoningTokens"))
                td = metrics_entry.get("tokenDetails")
                if isinstance(td, dict) and isinstance(td.get("input"), dict):
                    u_in = _safe_int(td["input"].get("tokenCount"))
                else:
                    u_in = (in_tot - cr - cw) if in_tot >= cr + cw else in_tot
                alloc_dur = (
                    (snap_dur_ms * (req_count / total_reqs)) if total_reqs > 0 else 0.0
                )
                _record_usage(
                    ts=shutdown_ts or last_ts or first_ts,
                    model=str(model_name),
                    uncached_input=u_in,
                    input_total=in_tot,
                    cache_read=cr,
                    cache_write=cw,
                    output=out_t,
                    reasoning=reas,
                    nano_aiu=_safe_int(metrics_entry.get("totalNanoAiu")),
                    multiplier=_safe_float(reqs_part.get("cost")),
                    duration_ms=alloc_dur,
                    calls=max(1, req_count),
                )

    # Finalize totals and derived rates
    wall_duration_ms = (
        max(0.0, (last_ts - first_ts).total_seconds() * 1000.0)
        if first_ts is not None and last_ts is not None
        else 0.0
    )

    models_out: dict[str, dict[str, Any]] = {}
    totals_bucket = _UsageBucket()
    priced_cost_sum = 0.0
    priced_tokens = 0
    unpriced_models: list[str] = []

    for model_name in sorted(model_buckets):
        b = model_buckets[model_name]
        b_dict = b.to_dict(model_name, rate_card=rate_card)
        models_out[model_name] = b_dict
        totals_bucket.add(
            uncached_input=b.uncached_input_tokens,
            input_total=b.input_tokens_total,
            cache_read=b.cache_read_tokens,
            cache_write=b.cache_write_tokens,
            output=b.output_tokens,
            reasoning=b.reasoning_tokens,
            nano_aiu=b.total_nano_aiu,
            multiplier=b.request_multiplier,
            duration_ms=b.api_duration_ms,
            calls=b.calls,
        )
        totals_bucket.subagent_calls += b.subagent_calls
        if b_dict["cost_usd"] is not None:
            priced_cost_sum += b_dict["cost_usd"]
            priced_tokens += b_dict["total_tokens"]
        else:
            unpriced_models.append(model_name)

    totals_dict = totals_bucket.to_dict(
        None,
        rate_card=None,
        active_duration_ms=active_turn_duration_ms or None,
    )
    if rate_card is not None and not unpriced_models and models_out:
        totals_dict["cost_usd"] = round(priced_cost_sum, 6)
        totals_dict["cost_source"] = "rate-card-complete"
    elif rate_card is not None and priced_tokens > 0:
        totals_dict["cost_usd"] = round(priced_cost_sum, 6)
        totals_dict["cost_source"] = "rate-card-partial"
    else:
        totals_dict["cost_usd"] = None
        totals_dict["cost_source"] = "unpriced"

    api_min = totals_bucket.api_duration_ms / 60_000.0
    active_min = active_turn_duration_ms / 60_000.0
    if totals_dict["cost_usd"] is not None:
        totals_dict["usd_per_api_minute"] = (
            round(totals_dict["cost_usd"] / api_min, 6) if api_min > 0 else None
        )
        totals_dict["usd_per_active_minute"] = (
            round(totals_dict["cost_usd"] / active_min, 6)
            if active_min > 0
            else totals_dict["usd_per_api_minute"]
        )
    totals_dict["priced_token_ratio"] = (
        round(priced_tokens / totals_dict["total_tokens"], 4)
        if totals_dict["total_tokens"] > 0 and rate_card is not None
        else None
    )
    totals_dict["unpriced_models"] = unpriced_models
    totals_dict["currency"] = rate_card.currency if rate_card is not None else None

    # Finalize per-day breakdown
    all_days = sorted(
        set(day_model_buckets)
        | set(day_turn_counts)
        | set(day_tool_counts)
        | set(day_active_ms)
    )
    by_day_out: dict[str, dict[str, Any]] = {}
    for d in all_days:
        d_models: dict[str, dict[str, Any]] = {}
        d_total = _UsageBucket()
        d_cost = 0.0
        d_unpriced: list[str] = []
        for mname in sorted(day_model_buckets.get(d, {})):
            mb = day_model_buckets[d][mname]
            md = mb.to_dict(mname, rate_card=rate_card)
            d_models[mname] = md
            d_total.add(
                uncached_input=mb.uncached_input_tokens,
                input_total=mb.input_tokens_total,
                cache_read=mb.cache_read_tokens,
                cache_write=mb.cache_write_tokens,
                output=mb.output_tokens,
                reasoning=mb.reasoning_tokens,
                nano_aiu=mb.total_nano_aiu,
                multiplier=mb.request_multiplier,
                duration_ms=mb.api_duration_ms,
                calls=mb.calls,
            )
            d_total.subagent_calls += mb.subagent_calls
            if md["cost_usd"] is not None:
                d_cost += md["cost_usd"]
            else:
                d_unpriced.append(mname)
        dtot = d_total.to_dict(None, active_duration_ms=day_active_ms.get(d) or None)
        if rate_card is not None and d_models and not d_unpriced:
            dtot["cost_usd"] = round(d_cost, 6)
            dtot["cost_source"] = "rate-card-complete"
        elif rate_card is not None and d_cost > 0:
            dtot["cost_usd"] = round(d_cost, 6)
            dtot["cost_source"] = "rate-card-partial"
        d_api_min = d_total.api_duration_ms / 60_000.0
        d_act_min = day_active_ms.get(d, 0.0) / 60_000.0
        if dtot["cost_usd"] is not None:
            dtot["usd_per_api_minute"] = (
                round(dtot["cost_usd"] / d_api_min, 6) if d_api_min > 0 else None
            )
            dtot["usd_per_active_minute"] = (
                round(dtot["cost_usd"] / d_act_min, 6)
                if d_act_min > 0
                else dtot["usd_per_api_minute"]
            )
        by_day_out[d] = {
            "turns": day_turn_counts.get(d, 0),
            "tool_calls": day_tool_counts.get(d, 0),
            "tool_failures": day_tool_failures.get(d, 0),
            "active_duration_ms": round(day_active_ms.get(d, 0.0), 2),
            "totals": dtot,
            "by_model": d_models,
        }

    # Finalize tool reliability stats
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
        sum_dur = sum(durs)
        total_tool_calls += calls_n
        total_tool_failures += fails_n
        total_tool_duration_ms += sum_dur
        total_tool_result_tokens += entry["result_tokens"]
        tools_out[tname] = {
            "calls": calls_n,
            "failures": fails_n,
            "failure_rate": round(fails_n / calls_n, 4) if calls_n > 0 else 0.0,
            "total_duration_ms": round(sum_dur, 2),
            "p50_duration_ms": _percentile(durs, 50),
            "p95_duration_ms": _percentile(durs, 95),
            "max_duration_ms": round(max(durs), 2) if durs else None,
            "total_result_tokens": entry["result_tokens"],
            "max_consecutive_failures": entry["max_consecutive_failures"],
            "top_errors": [
                {"signature": sig, "count": cnt}
                for sig, cnt in entry["errors"].most_common(3)
            ],
        }

    # Finalize guidance footprint & ingestion
    inst_list = sorted(
        (
            {
                **v,
                "est_tokens": max(1, v["total_chars"] // 4) if v["total_chars"] else 0,
            }
            for v in instruction_updates.values()
        ),
        key=lambda x: (-x["total_chars"], x["name"]),
    )
    skills_list = sorted(
        (
            {
                **v,
                "est_tokens": max(1, v["total_chars"] // 4) if v["total_chars"] else 0,
            }
            for v in skills_invoked.values()
        ),
        key=lambda x: (-x["total_chars"], -x["invocations"], x["skill"]),
    )
    files_list = sorted(
        guidance_files_read.values(),
        key=lambda x: (-x["est_tokens"], -x["reads"], x["path"]),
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
        "total_guidance_ingested_tokens_est": (
            sum(x["est_tokens"] for x in inst_list)
            + sum(x["est_tokens"] for x in skills_list)
            + sum(x["est_tokens"] for x in files_list)
        ),
    }

    uncompleted_subagents = max(0, subagents_started - subagents_completed)
    unclosed_turns = max(0, turn_start_count - turn_end_count)
    ended_mid_turn = last_event_type in (
        "assistant.turn_start",
        "tool.execution_start",
        "user.message",
    )
    unfinished_autopilot = entered_autopilot and task_complete_count == 0

    repo_name = _extract_repo_name(repository, origin, git_root, cwd)
    worktree_id = _extract_worktree_id(cwd, git_root, branch)

    return {
        "schema": SESSION_ANALYTICS_SCHEMA,
        "version": SESSION_ANALYTICS_VERSION,
        "session_id": session_id,
        "source_kind": ref.kind,
        "machine": str(effective_machine),
        "repository": repo_name,
        "branch": branch or None,
        "worktree_id": worktree_id,
        "summary": summary or None,
        "copilot_version": copilot_version or None,
        "selected_model": selected_model or None,
        "reasoning_effort": reasoning_effort or None,
        "context_tier": context_tier or None,
        "started_at": first_ts.strftime("%Y-%m-%dT%H:%M:%SZ") if first_ts else None,
        "ended_at": last_ts.strftime("%Y-%m-%dT%H:%M:%SZ") if last_ts else None,
        "start_day": _day_for_dt(first_ts, tz),
        "timezone": tz_name or "UTC",
        "accounting_source": accounting_source,
        "event_count": event_count,
        "turns": {
            "user_messages": user_message_count,
            "assistant_turns": turn_start_count,
            "completed_turns": turn_end_count,
            "wall_duration_ms": round(wall_duration_ms, 2),
            "active_duration_ms": round(active_turn_duration_ms, 2),
            "api_duration_ms": round(totals_bucket.api_duration_ms, 2),
            "tool_duration_ms": round(total_tool_duration_ms, 2),
        },
        "usage": {
            "totals": totals_dict,
            "by_model": models_out,
        },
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
    }
